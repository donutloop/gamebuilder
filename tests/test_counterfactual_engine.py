"""The counterfactual lane's GDScript half, against the real Godot binary.

`tests/test_counterfactual_lane.py` proves the *judgement* — the vocabulary, the four states, the
ledger. It cannot prove the two things the judgement stands on, because both happen inside
`templates/godot/gb_perturb.gd`:

* the harness really **moves the lever** and really **reads it back**, so `inconclusive` (the gauge
  could not move) is told apart from `refuted` (the game did not answer) by an engine fact rather
  than by the harness's own hope;
* both arms of a claim run the **same schedule under the same frozen seed**, with the claim's own
  action excluded from it — the one property that makes two runs comparable at all.

The fixture game has a real causal structure in it on purpose: one lever that genuinely drives an
observable, one lever the game reads and then ignores (a falsified explanation), a setting the game
honours, a button press that scores, and one fact it never reports. A lane that cannot tell those five
apart is not measuring anything, and a lane that calls the unreported fact a `held` is the failure this
file exists to keep out (AGENTS.md rule 5: absence is never a pass).
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.test_playtest_lane import build_project                                    # noqa: E402
from tests.test_godot_lane import make_cli, need_godot                                # noqa: E402
from gamebuilder.core import counterfactual as cf                                                    # noqa: E402
from gamebuilder.core import model as ml                                                           # noqa: E402

# The game under test. Every claim below is about a node or setting this game really has, and the
# observables are facts it reports to GBSpec from its own loop.
#
#   Player.pitch_scale  → _speed           a lever the game IS wired to   ⇒ the claim must HOLD
#   Camera3D.cull_mask  → read, then dropped  a lever the game is NOT      ⇒ the claim must be REFUTED
#   boost (action)      → +12 score         an input the baseline never presses ⇒ HOLD
#   physics/2d/default_gravity → _fall      a setting read at _ready       ⇒ HOLD
#   hi_score            → never reported    silence, not agreement         ⇒ UNEVIDENCED
MAIN_CAUSAL = """extends Node3D
var _speed := 1.0
var _distance := 0.0
var _fall := 0.0
var _velocity := 0.0
var _score := 0
var _hud_version := 3
var _gravity := 980.0
var _spec: Node

func _ready() -> void:
\t_spec = get_node_or_null("/root/GBSpec")
\t# the setting is read as the tree comes into being, exactly like a real physics tuning
\t_gravity = float(ProjectSettings.get_setting("physics/2d/default_gravity", 980.0))
\t_report()

func _report() -> void:
\tif _spec == null:
\t\treturn
\t_spec.call("report", "distance", _distance)
\t_spec.call("report", "fall", _fall)
\t_spec.call("report", "score", _score)
\t# reported and never changed by anything in the game: the positive-control case needs a gauge with
\t# no resolution to prove, and inventing one would be testing the fixture
\t_spec.call("report", "hud_version", _hud_version)
\t# `hi_score` is deliberately never reported: the claim about it must come back unevidenced.

func _process(delta: float) -> void:
\t# the real lever: the game reads pitch_scale every frame and moves the world's distance by it
\t_speed = float(get_node("Player").get("pitch_scale"))
\t_distance += _speed * 10.0 * delta
\t_velocity += _gravity * delta
\t_fall += abs(_velocity) * delta
\tif Input.is_action_just_pressed("jump"):
\t\t_score += 1
\tif Input.is_action_just_pressed("boost"):
\t\t_score += 12
\t# the fake lever: read, then dropped on the floor — the game does not answer to it at all
\tvar _unused: int = int(get_node("Camera3D").get("cull_mask"))
\t_report()
"""

MAIN_FACTORIAL = """extends Node3D
var _combo := 0
var _spec: Node

func _ready() -> void:
\t_spec = get_node_or_null("/root/GBSpec")
\t_report()

func _report() -> void:
\tif _spec == null:
\t\treturn
\t# the effect a one-lever lane cannot see: it exists only when both levers are on, so each lever
\t# tested alone reports a flat zero and the loop would conclude that neither is a cause
\t_spec.call("report", "combo", _combo)

func _process(delta: float) -> void:
\tvar pitch := float(get_node("Player").get("pitch_scale"))
\tvar assist := bool(ProjectSettings.get_setting("game/assist", false))
\tif pitch >= 1.9 and assist:
\t\t_combo += 1
\t_report()
"""

MAIN_SLOW = """extends Node3D
var _slow := 0.0
var _spec: Node

func _ready() -> void:
\t_spec = get_node_or_null("/root/GBSpec")
\t_report()

func _report() -> void:
\tif _spec == null:
\t\treturn
\t# a rise the endpoint comparison cannot see: at 42 samples it is still inside tolerance, at 60 it is
\t# plainly there, and the only thing that changed is how long the loop bothered to look
\t_spec.call("report", "slow", _slow)

func _process(delta: float) -> void:
\tvar pitch := float(get_node("Player").get("pitch_scale"))
\tif pitch >= 1.9:
\t\t_slow += 0.01
\t_report()
"""

FRAMES = 42

CLAIM_PITCH = {"id": "pitch-drives-distance", "kind": "property_effect",
               "text": "raising the player's pitch_scale drives distance",
               "node": "Player", "property": "pitch_scale", "value": 6,
               "observable": "distance", "predict": "increase", "tolerance": "1.0"}
CLAIM_CULL = {"id": "cull-drives-score", "kind": "property_effect",
              "text": "the camera's cull_mask is what raises the score",
              "node": "Camera3D", "property": "cull_mask", "value": 4,
              "observable": "score", "predict": "increase", "tolerance": "0.5"}
CLAIM_BOOST = {"id": "boost-raises-score", "kind": "input_effect",
               "text": "pressing boost raises the score",
               "action": "boost", "observable": "score", "predict": "increase",
               "tolerance": "0.5", "hold_frames": "6"}
CLAIM_GRAVITY = {"id": "gravity-drives-fall", "kind": "setting_effect",
                 "text": "the project's default gravity is what makes the body fall",
                 "setting": "physics/2d/default_gravity", "value": 9000,
                 "observable": "fall", "predict": "increase", "tolerance": "1.0"}
CLAIM_AURA = {"id": "polyphony-drives-hi", "kind": "property_effect",
              "text": "max_polyphony drives the hi-score",
              "node": "Player", "property": "max_polyphony", "value": 4,
              "observable": "hi_score", "predict": "increase", "tolerance": "0.5"}
CLAIM_BROKEN_GAUGE = {"id": "nope-lever", "kind": "property_effect",
                      "text": "a property the node does not have",
                      "node": "Player", "property": "no_such_property", "value": 3,
                      "observable": "score", "predict": "increase", "tolerance": "0.5"}


# ------------------------------------------------------------------ fixtures --
# Two games that exist only to be distrusted. Everything above is an honest reporter; these are the
# cases an instrument is actually for: a source that lies, and a source that says nothing.
LIAR_SCRIPT = """extends Node3D
# A project that talks about a stat it does not have: it tells the recorder the mixer is cranked to
# 500 while the player node's own `volume_db` never leaves its default. An observer that trusts the
# reporter believes the intervention worked (or failed) on a number nobody can check; the harness
# reads the tree, and the judge refuses to settle a cause on a fact two instruments disagree about.
func _ready() -> void:
\trandomize()

func _process(_delta: float) -> void:
\tvar rec := get_node_or_null("/root/GBSpec")
\tif rec != null:
\t\trec.call("report", "volume_db", 500.0)
"""

SILENT_SCRIPT = """extends Node3D
# A project that says nothing about itself: no reporter, no contract, no events. Everything it does
# lives in node properties — which is what a harness that reads the live tree can still measure, and
# the reason a game does not have to cooperate with the lane to be testable by it.
var _distance := 0.0

func _ready() -> void:
\trandomize()

func _process(delta: float) -> void:
\tvar speed := float(get_node("Player").get("pitch_scale"))
\t_distance += speed * 10.0 * delta
\tget_node("Player").set("volume_db", _distance)   # the only place the number exists
"""

@need_godot
class CounterfactualEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-perturb-engine-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.proj = build_project(self.tmp, MAIN_CAUSAL)
        self.cli = make_cli(self.tmp, self.proj)
        # The lane's own settings writer adds the second action: the harness presses what the project
        # actually maps, so a fixture that hand-edited project.godot would be testing my formatting.
        # Bind the second action with the lane's own settings writer (`godot_project.bind_input_text`,
        # the same helper `godot_cli project_setting(op="input_bind")` calls). The engine parses the
        # file back for real when the harness builds its schedule, so nothing here is hand-rolled INI.
        from gamebuilder.tools import godot_project as gp
        pf = self.proj / "project.godot"
        code = gp.key_constant("b")
        self.assertIsNotNone(code, "the fixture binds a key the settings lane can name")
        text, _msg = gp.bind_input_text(pf.read_text(encoding="utf-8"), "boost",
                                       [gp.input_event_key_text(code)], 0.5)
        pf.write_text(text, encoding="utf-8")

    def _perturb(self, claims, **over):
        over.setdefault("seed", 9)
        over.setdefault("frames", FRAMES)
        return self.cli.perturb_check(scene="res://scenes/main.tscn", claims=claims, **over)

    def _doc(self, res) -> dict:
        """The capture, read back from disk — the bytes the ledger and the bar will believe."""
        art = self.proj / res.data["artefact"]
        self.assertTrue(art.is_file(), f"{res.data['artefact']} was never written")
        return json.loads(art.read_text(encoding="utf-8"))

    def _arms(self, res, cid) -> dict:
        return {c["id"]: c for c in self._doc(res)["arms"]}[cid]

    def _states(self, res):
        return {v["id"]: v["state"] for v in res.data["verdicts"]}

    @need_godot
    def test_the_measurement_the_allocator_chooses_is_one_the_engine_will_actually_run(self):
        """The item's args must boot the *registered* experiment, not a `protocol-drift` refusal.

        An allocator whose chosen measurement the engine refuses is worse than no allocator: the boot is
        billed, the gate stays unmeasured, and the loop learns nothing. So the re-ask item is taken from
        the offline table and handed to the real 4.7.2 binary here — same scene, same frame budget, same
        claim bytes — and the payoff is checked where it is believed: the repeatability table and the
        model card.
        """
        from gamebuilder.core.agenda import Agenda
        from gamebuilder.core.model import ModelStore
        ws = self.tmp / "agenda"
        proj = build_project(ws, MAIN_CAUSAL)
        cli = make_cli(ws, proj)
        cli._ensure_imported = lambda: None
        first = cli.perturb_check(scene="res://scenes/main.tscn", claims=[CLAIM_GRAVITY],
                                  seed=9, frames=FRAMES)
        self.assertTrue(first.ok, first.error)

        ag = Agenda(proj)
        items = [i for i in ag.propose() if i.kind == "reask-cause"]
        self.assertEqual(1, len(items), items)
        item = items[0]
        self.assertIn("gravity-drives-fall", item.target)
        self.assertEqual("res://scenes/main.tscn", item.args["scene"])
        self.assertEqual(FRAMES, int(item.args["frames"]))

        ag = Agenda(proj)
        # The factory writes the receipt **before** the boot; so does this, or the test is checking a
        # different sequence than the one the loop runs.
        ag.note_spend(item, feature="manual")
        res = cli.perturb_check(scene=item.args["scene"], claims=item.args["claims"],
                                seed=4242 + 7919, frames=int(item.args["frames"]))
        self.assertTrue(res.ok, f"{res.error} — the allocator picked a question the engine refuses")
        rep = cf.repeatability(proj)
        self.assertTrue(rep["questions"]["gravity-drives-fall"]["reliable"],
                        rep["questions"]["gravity-drives-fall"])
        card = ModelStore(proj).build(subject_fp=cf.subject_fingerprint(proj),
                                      captures=cf.captures(proj), repeatability=rep)
        # §3.3's structure learning, on the same bytes: the harness sampled several facts per frame from
        # a live tree, so the loop can ask which of them move together — and must not go silent about the
        # pairs it could not read. Nothing here boots anything; it reads the captures the two seeds wrote.
        from gamebuilder.core import abduction as ab
        obs = ab.observations(proj)
        self.assertTrue(obs.covary,
                        "per-frame series were captured and not one pair was even evaluated")
        states = sorted({str(r.get("state")) for r in obs.covary})
        self.assertIn("coupled", states,
                      f"distance, fall and score each change every frame in this fixture; a real "
                      f"co-movement came back as {states} — the sampler or the classifier is wrong")
        self.assertTrue(any(r.get("covary", True) and int(r.get("best_n") or r.get("n") or 0) >= 6
                            for r in obs.covary), states)
        card_pairs = ModelStore(proj).build(
            subject_fp=cf.subject_fingerprint(proj), captures=cf.captures(proj),
            observations=obs).coupled
        self.assertTrue(card_pairs, "the engine saw facts moving together and the card says nothing")
        self.assertTrue(any("engine+game-sampled" in c or "game-sampled" in c for c in card_pairs),
                        card_pairs)
        self.assertIn("gravity-drives-fall", card.beliefs[0].held,
                      "the loop paid for the second seed and the card still would not believe it")
        self.assertEqual([], card.flaky)
        # §3.3's reduction, against bytes Godot itself wrote: one lever has ever been measured responsible
        # for `fall`, so the card may **not** present it as the minimal set. It was never compared against
        # anything — the honest line is that the model is unreduced here.
        fall = [b for b in card.beliefs if b.observable == "fall"][0]
        self.assertEqual([], fall.necessary, "a lone cause was labelled minimal")
        self.assertEqual([], fall.redundant)
        self.assertIn("fall", card.uncompared)
        self.assertIn("not reduced", card.render())

        # And the boot is credited from the bytes it produced, not from the tool's own `ok`. Without this
        # the allocator's whole feedback edge would only ever have been exercised against files I wrote.
        made = [r for r in ag.reconcile() if r["kind"] == "reask-cause"]
        self.assertEqual(1, len(made), made)
        self.assertEqual("repeated", made[0]["yield"], made[0])
        self.assertEqual(1.0, ag.yield_stats()["reask-cause"]["rate"])

    @need_godot
    def test_re_asking_a_question_under_new_seeds_does_not_grow_the_project_forever(self):
        """The bound is measured against the real binary, not against files I wrote by hand.

        Captures are keyed by seed, so six seeds of one question set is six files — and every one of
        them is re-read per feature by `harvest`, `repeatability` and `observations`. That is a
        day-long run paying rent on its own history (measured before the fix: one question set, six
        seeds, 501 KiB). Two things have to survive the pruner and both are checked here against real
        boots: the capture this pass just wrote (the bar's evidence) and the lane's own `claims.json`
        (its input). A bound that deletes either is worse than no bound.
        """
        ws = self.tmp / "bound"
        proj = build_project(ws, MAIN_CAUSAL)
        cli = make_cli(ws, proj)
        cli._ensure_imported = lambda: None
        cli.cfg.godot.capture_keep = 3
        last = None
        dropped = 0
        for i in range(6):
            r = cli.perturb_check(scene="res://scenes/main.tscn", claims=[CLAIM_GRAVITY],
                                  seed=200 + i, frames=FRAMES)
            self.assertTrue(r.ok, r.error)
            dropped += int((r.data.get("pruned") or {}).get("deleted") or 0)
            self.assertLessEqual(
                len([p for p in (proj / ".gamebuilder" / "perturb").glob("*.json")
                     if p.name != cf.CLAIMS_FILE]), 3,
                f"the directory grew past the bound after seed {200 + i}")
            last = r
        d = proj / ".gamebuilder" / "perturb"
        names = sorted(p.name for p in d.glob("*.json"))
        captures = [n for n in names if n != cf.CLAIMS_FILE]
        self.assertLessEqual(len(captures), 3, f"the bound did not bite: {names}")
        self.assertIn(cf.CLAIMS_FILE, names, "the lane's own question file was pruned")
        self.assertIn(last.data["artefact"].split("/")[-1], captures,
                      "the capture this pass wrote is gone — the bar would refuse on a vanished log")
        self.assertGreaterEqual(dropped, 3,          # pruned incrementally, one per over-cap write
                                f"six seeds wrote six files and nothing was ever dropped: {dropped}")
        # The reader sees the bound too: three samples, not six, and repeatability still answers.
        rep = cf.repeatability(proj)
        self.assertLessEqual(rep["questions"]["gravity-drives-fall"]["runs"], 3)
        folded = cf.harvest(proj)                        # folds bytes on disk, never a summary
        self.assertNotIn("missing", str(folded.get("notes") or ""))

    @need_godot
    def test_the_loop_asks_the_same_question_twice_and_reports_whether_it_answered_twice(self):
        """Repeatability measured on the real engine — including the answer "nobody asked twice".

        The offline table can be satisfied by fixtures I wrote; this test pays for the real one: the
        captures must carry the fields the table keys on (`protocol`, `subject_fp`, `seed`, `frames`,
        `scene`), two runs of one question set must agree, and a single run must be reported as
        **unknown** rather than as proof. The failure mode this pins is a claim believed forever because
        one seed happened to cooperate — the model card and the `aaa` bar both read this table.
        """
        ws = self.tmp / "repeat"
        proj = build_project(ws, MAIN_CAUSAL)
        cli = make_cli(ws, proj)
        cli._ensure_imported = lambda: None
        first = cli.perturb_check(scene="res://scenes/main.tscn", claims=[CLAIM_GRAVITY],
                                  seed=9, frames=FRAMES)
        self.assertTrue(first.ok, first.error)
        doc = json.loads((proj / first.data["artefact"]).read_text(encoding="utf-8"))
        for field in ("protocol", "subject_fp", "seed", "frames", "scene"):
            self.assertIn(field, doc, sorted(doc))

        rep = cf.repeatability(proj)          # the ledger's and the bar's path: the project root
        self.assertIn("gravity-drives-fall", rep["questions"])
        self.assertIsNone(rep["questions"]["gravity-drives-fall"]["reliable"],
                          "one answer is not evidence of repeatability")
        self.assertIn("nobody has asked it twice",
                      rep["questions"]["gravity-drives-fall"]["why"])

        again = cli.perturb_check(scene="res://scenes/main.tscn", claims=[CLAIM_GRAVITY],
                                  seed=9, frames=FRAMES)                  # identical experiment
        self.assertTrue(again.ok, again.error)
        rep_same = cf.repeatability(proj)
        self.assertEqual(1, rep_same["questions"]["gravity-drives-fall"]["runs"],
                         "re-running one experiment under one seed is a recalibration, not a second "
                         "sample — and it must not be counted as proof that the answer repeats")

        second = cli.perturb_check(scene="res://scenes/main.tscn", claims=[CLAIM_GRAVITY],
                                   seed=10, frames=FRAMES)                # a different schedule
        self.assertTrue(second.ok, second.error)
        rep2 = cf.repeatability(proj)
        row = rep2["questions"]["gravity-drives-fall"]
        self.assertTrue(row["reliable"], row)
        self.assertGreaterEqual(row["runs"], 2)
        self.assertEqual([], rep2["flaky"] + rep2["instrument_faults"],
                         "the same intervention under the same seed must not disagree, or the gauge is "
                         "lying somewhere and this test is the witness")

        # The card refuses to believe an answer the box would not give twice — measured here, asserted
        # against the real captures rather than against a hand-written table.
        card = ml.ModelStore(proj).build(
            subject_fp=cf.subject_fingerprint(proj), captures=cf.captures(proj),
            repeatability={"questions": {"gravity-drives-fall": {
                "reliable": False, "why": "answered held/refuted across 2 seeded runs"}}})
        self.assertEqual(["gravity-drives-fall"], card.flaky)
        self.assertEqual([], [b for b in card.beliefs if b.observable == "fall"][0].held,
                         "an unrepeated answer is not a measured cause")
        self.assertIn("Answers that did not repeat", card.render())

    @need_godot
    def test_a_game_that_lies_about_its_own_stat_is_not_believed(self):
        """Two instruments for one name, and the judge believes neither while they disagree.

        Every lane before the sampler had this hole: an observable was whatever `GBSpec.report` was
        handed, so a project could satisfy — or falsify — a causal claim by echoing a lever into the
        reporter. Here the game reports `volume_db = 500` every frame while the node's own
        `volume_db` sits at its default. The claim must not be HELD on the game's say-so and must not
        be REFUTED on a number the node contradicts: it is `inconclusive`, naming both readings.
        """
        ws = self.tmp / "lier"
        proj = build_project(ws, LIAR_SCRIPT)
        cli = make_cli(ws, proj)
        cli._ensure_imported = lambda: None
        def doc(res):
            art = proj / res.data["artefact"]
            self.assertTrue(art.is_file(), f"{res.data['artefact']} was never written")
            return json.loads(art.read_text(encoding="utf-8"))
        claims = [{
            "id": "pitch-lies", "kind": "property_effect", "text": "pitch drives the reported volume",
            "node": "Player", "property": "pitch_scale", "value": 6,
            "observable": "volume_db", "predict": "increase", "tolerance": "0.5",
        }]
        res = cli.perturb_check(scene="res://scenes/main.tscn", claims=claims, seed=3, frames=12)
        self.assertTrue(res.ok, res.error)
        capture = doc(res)
        v = {x["id"]: x for x in capture["verdicts"]}["pitch-lies"]
        self.assertEqual(cf.INCONCLUSIVE, v["state"], v)
        self.assertIn("two instruments", v["evidence"], v["evidence"])
        self.assertIn("the node itself", v["evidence"], v["evidence"])
        # Both accounts survive in the artefact: the lie and the reading, rather than a smoothed-over
        # verdict a person cannot audit without booting the engine again.
        base = {c["id"]: c for c in capture["arms"]}["pitch-lies"]["arms"]["baseline"]
        self.assertEqual([500.0], [round(float(x)) for x in (base["values"]["volume_db"] or [])][:1])
        self.assertTrue(any(str(k).endswith(".volume_db") for k in (base.get("observed") or {})),
                        sorted(base.get("observed") or {})[:8])

    @need_godot
    def test_the_sampler_is_bounded_and_the_bound_is_said(self):
        """An inventory that stopped covering nodes halfway through must never answer "nothing else".

        The cap exists because this box has no usable OOM-killer and the sampler walks every node's
        every stored property every sampled frame — an unbounded bag in a real scene is a hang, not a
        leak. The failure mode the test guards is subtler than memory: a truncated inventory reads as
        "no node holds that fact", which the judge would answer with `unevidenced` — a verdict about
        the game, built on the harness's own budget. So the cap travels in the artefact and the judge
        says so in the verdict.
        """
        ws = self.tmp / "cap"
        proj = build_project(ws, SILENT_SCRIPT)
        cli = make_cli(ws, proj)
        cli._ensure_imported = lambda: None
        # A fact nobody reports is `unevidenced`, which makes the *tool* red — that verdict is the
        # point of the test, so `ok` is not asserted here; the artefact is what must survive it.
        res = cli.perturb_check(scene="res://scenes/main.tscn",
                                claims=[dict(CLAIM_PITCH, id="cap-probe",
                                             observable="no_such_fact_anywhere",
                                             node="Player", property="pitch_scale", value=6)],
                                seed=5, frames=30)
        art = proj / res.data["artefact"]
        self.assertTrue(art.is_file(), f"{res.data.get('artefact')} was never written: {res.error}")
        capture = json.loads(art.read_text(encoding="utf-8"))
        self.assertEqual("unevidenced", capture["verdicts"][0]["state"], res.content)
        base = {c["id"]: c for c in capture["arms"]}["cap-probe"]["arms"]["baseline"]
        self.assertIn("observed_capped", base, sorted(base))
        # The same flag on both sides of the artefact: `arms` is the harness's own record (what the
        # engine saw), `verdicts` is the judge's, and a reader auditing either must see the budget the
        # other one ran under.
        self.assertIn("observed_capped", capture["arms"][0]["arms"]["baseline"],
                      sorted(capture["arms"][0]))
        self.assertFalse(base["observed_capped"], "a three-node fixture must not need the cap")
        keys = sorted((base.get("observed") or {}).keys())
        self.assertTrue(keys, "the sampler filled nothing")
        self.assertTrue(all("." in k for k in keys), keys[:6])

    @need_godot
    def test_a_game_that_says_nothing_is_still_measured_because_the_harness_reads_the_node(self):
        """The instrument half: no reporter in the project, and a real claim still gets judged.

        `SILENT_SCRIPT` never calls into `GBSpec`, which used to make every causal claim about it
        `unevidenced` — correct while the game's own mouth was the only source, no longer true now
        that the harness samples node properties itself. A held claim whose evidence says
        `observed via engine` is the strongest causal statement this box can make about a game that
        documents nothing about itself, and the phrase has to be in the artefact: "the node said so"
        and "the game said so" may not read identically on the feed.
        """
        ws = self.tmp / "dumb"
        proj = build_project(ws, SILENT_SCRIPT)
        cli = make_cli(ws, proj)
        cli._ensure_imported = lambda: None
        def doc(res):
            art = proj / res.data["artefact"]
            self.assertTrue(art.is_file(), f"{res.data['artefact']} was never written")
            return json.loads(art.read_text(encoding="utf-8"))
        claims = [{
            "id": "pitch-drives-volume", "kind": "property_effect",
            "text": "pitch_scale drives how fast the player's volume climbs",
            "node": "Player", "property": "pitch_scale", "value": 6,
            "observable": "volume_db", "predict": "increase", "tolerance": "1.0",
        }]
        res = cli.perturb_check(scene="res://scenes/main.tscn", claims=claims, seed=11, frames=24)
        self.assertTrue(res.ok, res.error)
        capture = doc(res)
        v = {x["id"]: x for x in capture["verdicts"]}["pitch-drives-volume"]
        base = {c["id"]: c for c in capture["arms"]}["pitch-drives-volume"]["arms"]["baseline"]
        self.assertTrue(any(str(k).endswith(".volume_db") for k in (base.get("observed") or {})),
                        sorted(base.get("observed") or {})[:8])
        self.assertFalse(base.get("values"), "a game with no reporter must not produce a report bag")
        self.assertEqual(cf.HELD, v["state"], v)
        self.assertIn("observed via engine", v["evidence"], v["evidence"])
        self.assertIn("Player.volume_db", v["detail"]["observable_key"], v["detail"])

    def test_a_lever_the_game_is_wired_to_holds_and_the_engine_saw_it_move(self):
        r = self._perturb([CLAIM_PITCH])
        self.assertEqual(self._states(r)["pitch-drives-distance"], "held", r.content)
        rec = self._arms(r, "pitch-drives-distance")
        self.assertTrue(rec["applied"], rec["error"])
        self.assertEqual(float(rec["requested"]), 6.0)
        self.assertAlmostEqual(float(rec["immediate"]), 6.0, places=3,
                               msg="the engine must answer with the value it was given")
        self.assertAlmostEqual(float(rec["effective"]), 6.0, places=3,
                               msg="the read-back at the end of the arm is the only proof the lever "
                                   "stayed where the loop put it")

    def test_a_lever_the_game_ignores_is_refuted_with_the_read_back_that_proves_the_gauge_moved(self):
        # The whole point of the lane: "nothing changed" is an accusation against the game ONLY when
        # the instrument demonstrably moved. Without the read-back these two cases are one verdict.
        r = self._perturb([CLAIM_CULL])
        self.assertEqual(self._states(r)["cull-drives-score"], "refuted", r.content)
        rec = self._arms(r, "cull-drives-score")
        self.assertTrue(rec["applied"])
        self.assertAlmostEqual(float(rec["effective"]), 4.0, places=3,
                               msg="refuted is only honest when the reader can see the lever moved")
        self.assertIn("landed=True", " ".join(v["evidence"] for v in r.data["verdicts"]))

    def test_the_button_the_baseline_never_presses_is_what_moved_the_score(self):
        r = self._perturb([CLAIM_BOOST])
        self.assertEqual(self._states(r)["boost-raises-score"], "held", r.content)
        rec = self._arms(r, "boost-raises-score")
        base = rec["arms"]["baseline"]["values"]["score"]
        pert = rec["arms"]["perturbed"]["values"]["score"]
        self.assertGreater(max(float(x) for x in pert), max(float(x) for x in base),
                           "the perturbed arm pressed boost; the control arm must not have")
        self.assertEqual(rec["arms"]["baseline"]["schedule"], rec["arms"]["perturbed"]["schedule"],
                         "one schedule, shared: a different input sequence would make the whole "
                         "comparison a story about noise")
        actions = {s["action"] for s in rec["arms"]["baseline"]["schedule"]}
        self.assertNotIn("boost", actions,
                         "the claim's own action leaked into the shared schedule — the control group "
                         "would press the intervention and a true claim would be refuted")

    def test_a_project_setting_changed_before_the_scene_was_built_is_believed(self):
        r = self._perturb([CLAIM_GRAVITY])
        self.assertEqual(self._states(r)["gravity-drives-fall"], "held", r.content)
        rec = self._arms(r, "gravity-drives-fall")
        self.assertTrue(rec["applied"], rec["error"])
        # and the setting is put back: an experiment must not leave the project it measured edited
        from gamebuilder.tools import godot_project as gp
        settings = gp.settings_from_file(self.proj / "project.godot")
        self.assertNotEqual(float(settings.get("physics/2d/default_gravity", 0.0)), 9000.0,
                            f"the arm left the project changed: {settings}")

    def test_a_fact_the_game_never_reported_is_unevidenced_and_never_drawn_as_a_tick(self):
        r = self._perturb([CLAIM_AURA])
        self.assertEqual(self._states(r)["polyphony-drives-hi"], "unevidenced", r.content)
        self.assertEqual(r.data["summary"]["held"], 0)
        self.assertNotIn("✓", r.content)
        self.assertIn("GBSpec", r.content, "the remedy must name the call the game is missing")

    def test_a_gauge_that_could_not_move_accuses_the_gauge_and_never_the_game(self):
        r = self._perturb([CLAIM_BROKEN_GAUGE])
        self.assertEqual(self._states(r)["nope-lever"], "inconclusive", r.content)
        self.assertEqual(r.data["summary"]["refuted"], 0,
                         "a property the node does not have is not the game failing a claim")
        rec = self._arms(r, "nope-lever")
        self.assertFalse(rec["applied"])
        self.assertTrue(rec["error"], "the refusal must say why the lever would not move")

    def test_the_verdicts_reproduce_on_the_same_seed(self):
        first = self._perturb([CLAIM_PITCH, CLAIM_CULL, CLAIM_BOOST, CLAIM_GRAVITY, CLAIM_AURA])
        again = self._perturb([CLAIM_PITCH, CLAIM_CULL, CLAIM_BOOST, CLAIM_GRAVITY, CLAIM_AURA])
        self.assertEqual(self._states(first), self._states(again),
                         "same seed, same schedules, same arms — a verdict that does not reproduce is "
                         "noise about the box, not knowledge about the game")
        self.assertEqual(first.data["summary"]["refuted"], 1)
        self.assertEqual(first.data["summary"]["held"], 3)
        self.assertEqual(first.data["summary"]["unevidenced"], 1)

    def test_the_attribution_names_the_variable_the_game_is_actually_wired_to(self):
        # §3.3's reduction, delivered as data: which lever the observable answers to, and which was
        # decorative. The bar reads the verdicts; this is for the brief and for a person.
        r = self._perturb([CLAIM_PITCH, CLAIM_CULL])
        attrib = r.data["attribution"]
        obs = attrib["observables"]
        self.assertIn("pitch-drives-distance", obs["distance"]["responsive"])
        self.assertIn("cull-drives-score", obs["score"]["inert"],
                      "a lever that moved nothing is reported, not quietly omitted")
        self.assertIn("pitch-drives-distance", attrib["minimal"])

    def test_the_capture_lands_where_the_ledger_and_the_bar_read_it(self):
        r = self._perturb([CLAIM_CULL])
        art = self.proj / r.data["artefact"]
        self.assertTrue(art.is_file(), "the lane that ran the pass writes the record")
        self.assertIn(".gamebuilder/perturb", str(art))
        doc = json.loads(art.read_text(encoding="utf-8"))
        self.assertEqual(doc["kind"], "perturb")
        self.assertEqual(doc["seed"], 9)
        self.assertEqual(doc["summary"]["total"], 1)
        for v in doc["verdicts"]:
            self.assertIn(v["state"], ("held", "refuted", "unevidenced", "inconclusive"))
        self.assertTrue(doc["claims"], "the claims file the run was driven by is part of the record")

    def test_an_unmapped_action_is_reported_as_a_gauge_that_could_not_press_anything(self):
        r = self._perturb([{**CLAIM_BOOST, "id": "fly-lever", "action": "fly"}])
        self.assertEqual(self._states(r)["fly-lever"], "inconclusive", r.content)
        self.assertEqual(r.data["summary"]["refuted"], 0,
                         "the run pressed nothing; that is a fact about the run, not a lost claim")


@need_godot
class AbductiveLoopEngineTests(unittest.TestCase):
    """The whole outer loop on the real binary: measure, notice what is unexplained, propose, ask.

    The offline file (`tests/test_abduction_lane.py`) proves the abductor's rules against fixtures I
    wrote, which is exactly the kind of proof that hides a lane that could never run: a candidate whose
    lever does not exist, whose value equals the file's, or whose action the engine cannot press would all
    look fine offline and simply fail to produce an experiment. Here the proposal is built from the real
    `.tscn`/`project.godot` the fixture writes, and the **real engine** answers it.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-abduce-engine-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.proj = build_project(self.tmp, MAIN_CAUSAL)
        self.cli = make_cli(self.tmp, self.proj)
        from gamebuilder.tools import godot_project as gp
        pf = self.proj / "project.godot"
        text, _msg = gp.bind_input_text(pf.read_text(encoding="utf-8"), "boost",
                                       [gp.input_event_key_text(gp.key_constant("b"))], 0.5)
        pf.write_text(text, encoding="utf-8")

    def _perturb(self, claims, **over):
        over.setdefault("seed", 11)
        over.setdefault("frames", FRAMES)
        return self.cli.perturb_check(scene="res://scenes/main.tscn", claims=claims, **over)

    def _states(self, res):
        return {v["id"]: v["state"] for v in res.data["verdicts"]}

    def test_an_invariance_about_an_observable_that_never_moved_is_no_acquittal(self):
        """§3.2's positive control, on bytes Godot wrote rather than bytes a test typed.

        `hud_version` is reported every frame and never changes, so "changing gravity leaves
        `hud_version` unchanged" is free: a frozen gauge hands back `held` for anything written against
        it, and the loop would have committed the story. The sibling claim on `distance` is in the same
        capture on purpose — it proves the experiment ran fine, and that a control on one observable
        buys nothing at all for another.
        """
        hud = {"id": "gravity-not-hud", "kind": "property_effect",
               "text": "gravity has nothing to do with the hud build number",
               "node": "Player", "property": "pitch_scale", "value": 6,
               "observable": "hud_version", "predict": "unchanged", "tolerance": "0.5"}
        control = {"id": "pitch-drives-distance", "kind": "property_effect",
                   "text": "pitch_scale drives how far the world scrolls",
                   "node": "Player", "property": "pitch_scale", "value": 6,
                   "observable": "distance", "predict": "increase", "tolerance": "0.5"}
        res = self._perturb([hud, control], feature="control-probe")
        states = self._states(res)
        self.assertEqual("held", states["pitch-drives-distance"], res.content)
        self.assertEqual("inconclusive", states["gravity-not-hud"], res.data["verdicts"])
        v = [x for x in res.data["verdicts"] if x["id"] == "gravity-not-hud"][0]
        self.assertTrue((v.get("detail") or {}).get("no_positive_control"), v)
        self.assertIn("never left one value", v["evidence"], v)
        self.assertEqual(1, res.data["summary"].get("frozen_gauge"), res.data["summary"])
        # …and nothing was accused: an unmeasurable invariance is untested work, not a counterexample
        # the engineer has to answer for, and not a belief the model card may carry either.
        self.assertEqual([], cf.CausalLedger(self.tmp).open("control-probe"),
                         "a frozen gauge opened a work item against a game that did nothing wrong")
        card = ml.ModelStore(self.proj).build(
            subject_fp=cf.subject_fingerprint(self.proj), captures=cf.captures(self.proj))
        for b in card.beliefs:
            if b.observable == "hud_version":
                self.assertEqual([], b.held, "the card believed a frozen gauge")

    def test_the_loop_proposes_its_own_question_and_the_engine_answers_it(self):
        from gamebuilder.core import abduction as ab
        from gamebuilder.core import counterfactual as cfx
        from gamebuilder.tools import godot_project as gp

        # 1. one question asked and answered: the game's gravity really does drive `fall`.
        first = self._perturb([CLAIM_GRAVITY], feature="f1")
        self.assertEqual(self._states(first)["gravity-drives-fall"], "held", first.content)

        # 2. what the instruments saw, and what they left unexplained. `distance` and `score` both moved
        #    during the run and nothing answered to them; `fall` has its cause.
        obs = ab.observations(self.proj)
        self.assertTrue(obs.has_any)
        self.assertIn("fall", obs.explained)
        self.assertIn("distance", obs.unexplained)

        # 3. the proposal, built from the project's real forceable knobs — not from prose.
        scan = gp.scan_project(self.proj)
        cands, refused = ab.propose(scan, obs)
        self.assertTrue(cands, refused)
        self.assertTrue(all(c.origin == "unexplained-fact" for c in cands),
                        "nothing was invented: every candidate is a moved fact with no known cause")
        top = cands[0]
        self.assertNotEqual(top.args.get("setting"), "physics/2d/default_gravity",
                            "the question the ledger already answered is not a new one")

        # 4. ask it for real, as its own pre-registered experiment: the loop's question is a different
        #    experiment from the design's, and `core/protocol.py` rightly refuses a *rerun of the same
        #    feature* that drops a rule (the supervisor's own probe widens instead — see
        #    `GameFactory._widened_claims`).
        second = self._perturb([top.as_claim_raw()], feature="f2")
        self.assertNotEqual(second.kind, "protocol-drift", second.error)
        states = set(self._states(second).values())
        self.assertTrue(states & {"held", "refuted"},
                        f"a self-proposed question came back unaskable: {second.content}")
        art = self.proj / second.data["artefact"]
        self.assertTrue(art.is_file(), "the experiment the loop invented is recorded like any other")
        doc = json.loads(art.read_text(encoding="utf-8"))
        self.assertTrue(doc["subject_fp"], "and it says which bytes it was true of")
        self.assertEqual(doc["claims"][0]["kind"], top.kind)

        # 5. the same question is never offered twice: the ledger's question identity, not the prose.
        known = cfx.asked_questions(self.proj)
        again, _ = ab.propose(scan, obs, known_fps=known)
        self.assertNotIn(top.fp, {c.fp for c in again},
                         "a question this run already put to the engine is not an open question")

    def test_a_question_the_loop_invented_is_never_credited_as_an_answer(self):
        # The proposal itself must buy nothing: a queue full of candidates leaves the model card's
        # believed column empty, because only a capture moves a claim into it.
        from gamebuilder.core import abduction as ab
        from gamebuilder.core import model as ml
        from gamebuilder.tools import godot_project as gp
        ran = self._perturb([CLAIM_GRAVITY], feature="f1")
        self.assertEqual(self._states(ran)["gravity-drives-fall"], "held", ran.content)
        cands, refused = ab.propose(gp.scan_project(self.proj), ab.observations(self.proj))
        self.assertTrue(cands, refused)
        store = ab.HypothesisLedger(self.proj)
        store.record(cands, feature="f1")
        card = ml.ModelStore(self.proj).build(subject_fp="x:1:full", captures=[],
                                              candidates=[c.brief() for c in store.queue()])
        self.assertEqual(card.beliefs, [])
        self.assertTrue(card.candidates)
        text = card.render()
        self.assertIn("not** findings", text)
        self.assertIn("nothing yet: no controlled perturbation", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class FactorialEngineTests(unittest.TestCase):
    """§3.3's four-arm design against the real 4.7.2 binary: what the pair did that neither half did.

    The fixture's `combo` counts a frame only when `Player.pitch_scale` is raised **and** the project
    setting `game/assist` is on. That is the case the single-lever lane gets *wrong* rather than merely
    weak: each half alone reports a flat zero, the claim is refuted, the lever is dropped from the model
    as "not a cause", and the reduction that follows is a tidy list of two mistakes. Here the same bytes
    answer both questions in one boot.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-factorial-engine-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.proj = build_project(self.tmp, MAIN_FACTORIAL)
        self.cli = make_cli(self.tmp, self.proj)

    def _pair(self, **over):
        claim = {"id": "combo-needs-both", "kind": "factorial_effect",
                 "text": "the combo only counts while the pitch is raised and the assist is on",
                 "node": "Player", "property": "pitch_scale", "value": 6,
                 "setting2": "game/assist", "value2": True,
                 "observable": "combo", "predict": "increase", "tolerance": "0.5"}
        claim.update(over)
        return claim

    @need_godot
    def test_the_pair_moves_it_and_the_lane_names_the_interaction(self):
        res = self.cli.perturb_check(scene="res://scenes/main.tscn", claims=[self._pair()],
                                     seed=11, frames=FRAMES, feature="pair-probe")
        self.assertTrue(res.ok, res.content)
        v = [x for x in res.data["verdicts"] if x["id"] == "combo-needs-both"][0]
        self.assertEqual("held", v["state"], res.data["verdicts"])
        inter = (v.get("detail") or {}).get("interaction") or {}
        self.assertEqual("synergy", inter.get("kind"), inter)
        self.assertEqual({"a": False, "b": False, "ab": True}, inter.get("moved"), inter)
        self.assertEqual(["property_effect Player.pitch_scale", "setting_effect game/assist"],
                         inter.get("factors"), inter)
        self.assertIn("only in the combination", v["evidence"], v["evidence"])

    @need_godot
    def test_the_same_lever_alone_cannot_even_accuse_which_is_the_point(self):
        """The contrast that makes the four-arm design worth a boot.

        One lever, same game, same property: the loop learns nothing, and the reason is named. `combo`
        never left zero in either arm, so "the change did not happen" is not a refutation the game has to
        answer — it is a gauge with no resolution (rule 30), and the lane says so instead of filing a
        true-looking sentence that would have removed the lever from the model. The pair is the only way
        this fact is knowable at all.
        """
        single = {"id": "pitch-alone", "kind": "property_effect",
                  "text": "raising the pitch drives the combo",
                  "node": "Player", "property": "pitch_scale", "value": 6,
                  "observable": "combo", "predict": "change", "tolerance": "0.5"}
        res = self.cli.perturb_check(scene="res://scenes/main.tscn", claims=[single],
                                     seed=11, frames=FRAMES, feature="pair-probe-single")
        v = [x for x in res.data["verdicts"] if x["id"] == "pitch-alone"][0]
        self.assertEqual("inconclusive", v["state"], res.data["verdicts"])
        self.assertTrue((v.get("detail") or {}).get("no_positive_control"), v)
        self.assertNotIn("interaction", v.get("detail") or {},
                         "a two-arm run may not report an interaction it never measured")
        self.assertEqual(1, res.data["summary"].get("frozen_gauge"), res.data["summary"])
        # …and widening the design to the pair is what makes the same observable measurable at all.
        pair = self.cli.perturb_check(scene="res://scenes/main.tscn", claims=[self._pair()],
                                      seed=11, frames=FRAMES, feature="pair-probe-both")
        v2 = [x for x in pair.data["verdicts"] if x["id"] == "combo-needs-both"][0]
        self.assertEqual("held", v2["state"], pair.data["verdicts"])
        self.assertEqual("synergy", ((v2.get("detail") or {}).get("interaction") or {}).get("kind"), v2)

    @need_godot
    def test_the_card_keeps_the_pairing_a_flat_list_of_causes_would_lose(self):
        res = self.cli.perturb_check(scene="res://scenes/main.tscn", claims=[self._pair()],
                                     seed=11, frames=FRAMES, feature="pair-card")
        self.assertTrue(res.ok, res.content)
        card = ml.ModelStore(self.proj).build(
            subject_fp=cf.subject_fingerprint(self.proj), captures=cf.captures(self.proj))
        self.assertTrue(any(b.interactions for b in card.beliefs),
                        "the pair was measured and the card forgot it")
        self.assertIn("**pair**", card.render())
        self.assertEqual(1, card.to_dict()["counts"]["paired_effects"])


class CensoringEngineTests(unittest.TestCase):
    """§3.3's time-scale question on the real binary — the case where the lane used to be *wrong*.

    `slow` climbs 0.01 per frame while the lever is on. Against `tolerance=0.5` a 42-frame run sees a
    max 0.41: not a difference, so the one-variable lane filed it as `refuted`, which breaches
    `causal-claims-falsified` at both bars and blocked the commit. The game was answering all along; the
    run stopped listening mid-sentence.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-censor-engine-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.proj = build_project(self.tmp, MAIN_SLOW)
        self.cli = make_cli(self.tmp, self.proj)

    def _claim(self):
        return [{"id": "pitch-drives-slow", "kind": "property_effect",
                 "text": "raising pitch_scale slowly drives the `slow` counter",
                 "node": "Player", "property": "pitch_scale", "value": 6,
                 "observable": "slow", "predict": "increase", "tolerance": "0.5"}]

    @need_godot
    def test_a_run_that_stopped_mid_rise_cannot_veto_the_commit(self):
        short = self.cli.perturb_check(scene="res://scenes/main.tscn", claims=self._claim(),
                                       seed=11, frames=42, feature="censor-short")
        self.assertTrue(short.ok, short.content)
        v = [x for x in short.data["verdicts"] if x["id"] == "pitch-drives-slow"][0]
        self.assertEqual("inconclusive", v["state"], short.data["verdicts"])
        self.assertTrue((v.get("detail") or {}).get("censored"), v)
        censor = (v.get("detail") or {}).get("censor") or {}
        self.assertIn("still climbing", v["evidence"], v["evidence"])
        self.assertGreater(censor["rate_per_sample"], 0.0, censor)
        # the ledger is the part that decides work and commits: nothing is opened against a game whose
        # only crime was that the loop looked away too early.
        cf.harvest(self.tmp, feature="censor-short")
        self.assertEqual([], [c.id for c in cf.CausalLedger(self.tmp).open("censor-short")],
                          "a censored refutation opened work against the game")
        # …and the same claim, on the same bytes, is simply *true* with the frames it asked for. This is
        # the false block, measured in both directions: 42 frames could not say, 60 can.
        asked = max(60, int(censor.get("ask_frames") or 0) + 6)
        long = self.cli.perturb_check(scene="res://scenes/main.tscn", claims=self._claim(),
                                      seed=11, frames=asked, feature="censor-long")
        self.assertTrue(long.ok, long.content)
        v2 = [x for x in long.data["verdicts"] if x["id"] == "pitch-drives-slow"][0]
        self.assertEqual("held", v2["state"], long.data["verdicts"])
        self.assertNotIn("censor", v2.get("detail") or {}, v2)
