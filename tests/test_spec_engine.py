"""The invariant lane's GDScript half, against the real Godot binary.

The offline tests in `tests/test_spec_lane.py` prove the *judgement*. Only an engine run can prove the
two things the judgement stands on:

* `GBSpec` really receives what a game calls (`report`, `report_list`, `report_state`, `event`), and
  the runner really samples it per frame;
* a falsification **reproduces** — same seed, same schedules, same broken rule — which is only true
  because the runner freezes the game's RNG per trial.

The fixture game has a real logic bug in it on purpose (a score that wraps to zero, a cell list that
duplicates, a death with no hit behind it). A lane that cannot catch that catches nothing, and a lane
that calls an unreported fact a `pass` is the failure this file exists to keep out.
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

from tests.test_playtest_lane import build_project                                   # noqa: E402
from tests.test_godot_lane import make_cli, need_godot                            # noqa: E402

# The game with a bug in it. `jump` is the only mapped action in the fixture, so every tap is a jump
# and the defects below are reachable from the seeded schedules deterministically.
MAIN_BUGGY = """extends Node3D
var _score := 0
var _jumps := 0
var _cells: Array = []
var _phase := "playing"
var _hit := false
var _spec: Node

func _ready() -> void:
\t_spec = get_node_or_null("/root/GBSpec")
\tvar arena := Node3D.new()
\tarena.name = "Arena"              # built at runtime: only a live tree can prove it exists
\tadd_child(arena)
\t_report()

func _report() -> void:
\tif _spec == null:
\t\treturn
\t_spec.call("report", "score", _score)
\t_spec.call("report", "hit", 1 if _hit else 0)
\t_spec.call("report_list", "cells", _cells)
\t_spec.call("report_state", "phase", _phase)

func _process(_delta: float) -> void:
\tif not Input.is_action_just_pressed("jump"):
\t\treturn
\t_jumps += 1
\t_score += 1
\tif _score >= 3:
\t\t_score = 0                     # THE DEFECT: a reset path that lets the score fall
\t_cells = ["0,0", "0,0"]           # THE DEFECT: the snake overlaps itself
\tif _jumps <= 1:
\t\t_hit = true
\tif _jumps == 2:
\t\t_hit = false                    # the hit expires on the second jump …
\tif _jumps >= 4:
\t\t_phase = "dead"                 # … and the player dies two jumps later: no guard behind it
\tif _spec != null:
\t\t_spec.call("event", "ate", {"score": _score})
\t\tif _phase == "dead":
\t\t\t_spec.call("event", "died", {})
\t_report()
"""

# The same game with the recorder unhooked — the fixture that keeps the lane honest. A spec run that
# measured nothing must come back `unevidenced`; if it ever says "pass", this file is the witness.
MAIN_SILENT = """extends Node3D
var _score := 0

func _ready() -> void:
\tvar arena := Node3D.new()
\tarena.name = "Arena"
\tadd_child(arena)

func _process(_delta: float) -> void:
\tif Input.is_action_just_pressed("jump"):
\t\t_score += 1
"""

RULES = [
    {"id": "score-never-falls", "kind": "monotonic", "text": "the score never falls during a run",
     "args": {"subject": "score"}},
    {"id": "cells-distinct", "kind": "distinct_members", "text": "the snake never overlaps itself",
     "args": {"subject": "cells"}},
    {"id": "death-needs-a-hit", "kind": "guarded_transition",
     "text": "the player only dies while holding a hit",
     "args": {"subject": "phase", "from_state": "playing", "to_state": "dead", "guard": "hit"}},
    {"id": "ate-needs-a-jump", "kind": "event_after_input", "text": "eating follows a jump",
     "args": {"event": "ate", "actions": ["jump"]}},
    {"id": "arena-in-tree", "kind": "nodes_exist", "text": "the arena is in the running tree",
     "args": {"nodes": ["Arena"]}},
    {"id": "hi-score-never-falls", "kind": "monotonic",
     "text": "the best score never falls — nobody reports it, so this may not pass",
     "args": {"subject": "hi_score"}},
]


# ------------------------------------------------------------------ lying / silent fixtures --
# The reporter that talks its way out of a defect: `volume_db` never falls *in the transcript*, while
# the player node's own value resets every third jump. Before the sampler the rule was judged entirely
# on what the author chose to say, so a project could pass `monotonic` by reporting a smoothed copy of
# a broken counter. What the judge must do with that pair is **refuse it** (it cannot tell which
# witness lies), and refusing is the property that matters: a smoothed report may not buy a pass.
MAIN_LYAR = """extends Node3D
var _real := 0
var _shown := 0

func _ready() -> void:
\tvar arena := Node3D.new()
\tarena.name = "Arena"
\tadd_child(arena)

func _process(_delta: float) -> void:
\tif not Input.is_action_just_pressed("jump"):
\t\treturn
\t_real += 1
\tif _real >= 3:
\t\t_real = 0                     # THE DEFECT, in the game state a reader can check
\t_shown += 1                      # THE STORY: a counter that only ever climbs
\tget_node("Player").set("volume_db", float(_real * 100))
\tvar rec := get_node_or_null("/root/GBSpec")
\tif rec != null:
\t\trec.call("report", "volume_db", float(_shown))
"""

# The same defect with no reporter at all: the only place the counter exists is the node. Nothing can
# pass this rule and nothing can blame the game for silence — the instrument reads the tree.
MAIN_SILENT_BUGGY = """extends Node3D
var _real := 0

func _process(_delta: float) -> void:
\tif not Input.is_action_just_pressed("jump"):
\t\treturn
\t_real += 1
\tif _real >= 3:
\t\t_real = 0
\tget_node("Player").set("volume_db", float(_real * 100))
"""

RULE_VOLUME = [{"id": "volume-never-falls", "kind": "monotonic",
                "text": "the mixer level never falls during a run",
                "args": {"subject": "volume_db"}}]


@need_godot
class SpecEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-spec-engine-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.proj = build_project(self.tmp, MAIN_BUGGY)
        self.cli = make_cli(self.tmp, self.proj)

    def _spec(self, **kw):
        kw.setdefault("trials", 3)
        kw.setdefault("seed", 11)
        kw.setdefault("frames", 60)
        kw.setdefault("invariants", RULES)
        return self.cli.spec_check(scene="res://scenes/main.tscn", **kw)

    @need_godot
    def test_a_reporter_that_smooths_a_broken_counter_cannot_buy_a_pass(self):
        """Two witnesses, two stories: the rule is refused, and *refusing* is the property.

        `MAIN_LYAR` reports a level that only climbs while the player node's own `volume_db` resets
        every third jump. The judge may not call the node the liar and may not call the reporter the
        liar, so it refuses the pair — `unevidenced`, naming both readings. What this test forbids is
        the alternative: a `pass` earned by a transcript, which is the observability theatre the whole
        lane exists to close. `fail` would also be wrong here (it would convict the game on evidence
        the box contradicts itself about), so the assertion is exact rather than "not pass".
        """
        proj = build_project(self.tmp / "lyar", MAIN_LYAR)
        cli = make_cli(self.tmp / "lyar", proj)
        r = cli.spec_check(scene="res://scenes/main.tscn", invariants=RULE_VOLUME,
                           trials=2, seed=5, frames=40)
        v = {x["id"]: x for x in r.data["verdicts"]}["volume-never-falls"]
        self.assertEqual("unevidenced", v["state"], v)
        self.assertIn("two instruments", v["evidence"], v["evidence"])
        self.assertIn("Player.volume_db", v["evidence"], v["evidence"])
        art = self.proj / ".gamebuilder" / "spec" / "main.json"      # read this fixture's own bytes
        art = proj / ".gamebuilder" / "spec" / "main.json"
        import json as _json
        doc = _json.loads(art.read_text(encoding="utf-8"))
        trial = (doc.get("sampled") or [{}])[0]
        keys = sorted((trial.get("observed") or {}).keys())
        self.assertTrue(any(k.endswith("Player.volume_db") for k in keys), keys[:12])

    @need_godot
    def test_a_rule_is_falsified_from_the_node_alone_with_no_reporter_in_the_game(self):
        """The instrument half on the real engine: a game that says nothing is still policed.

        `MAIN_SILENT_BUGGY` never calls into the recorder — the counter exists only as a node property.
        Judged on the transcript the rule would be `unevidenced` (correct but toothless); judged on the
        sampler's own reading it is a **falsification** that carries the node it read. That difference
        is the whole point of the lane: `unevidenced` means the loop learned nothing, `fail` means the
        box caught the game breaking a promise nobody had to help it check.
        """
        proj = build_project(self.tmp / "silent_buggy", MAIN_SILENT_BUGGY)
        cli = make_cli(self.tmp / "silent_buggy", proj)
        r = cli.spec_check(scene="res://scenes/main.tscn", invariants=RULE_VOLUME,
                           trials=2, seed=5, frames=40)
        v = {x["id"]: x for x in r.data["verdicts"]}["volume-never-falls"]
        self.assertEqual("fail", v["state"], v)
        self.assertEqual("engine", v["via"], v)
        self.assertIn("measured by the harness", v["evidence"], v["evidence"])
        self.assertIn("Player.volume_db", v["evidence"], v["evidence"])
        self.assertFalse(r.ok, "a falsified rule is never an ok result")
        self.assertIn("repro:", r.content, "the feed line must carry the input that broke it")

    def test_the_lane_falsifies_what_the_game_actually_breaks(self):
        r = self._spec()
        ids = {v["id"]: v["state"] for v in r.data["verdicts"]}
        s = r.data["summary"]
        self.assertEqual(s["failed"], 3,
                         "the score fall, the self-overlap and the unguarded death must all be "
                         f"caught:\n{r.content}")
        self.assertEqual(ids["score-never-falls"], "fail")
        self.assertEqual(ids["cells-distinct"], "fail")
        self.assertEqual(ids["death-needs-a-hit"], "fail")
        # …and the rules that are *satisfied* have to be satisfied for the right reason: the arena is
        # only in the tree because _ready() put it there, which no static scan could see.
        self.assertEqual(ids["arena-in-tree"], "pass", r.content)
        self.assertEqual(ids["ate-needs-a-jump"], "pass", r.content)
        self.assertFalse(r.ok, "a falsified rule is never an ok result")
        self.assertIn("repro:", r.content, "the feed line must carry the input that broke it")

    def test_a_fact_nobody_reported_is_unevidenced_and_never_a_pass(self):
        r = self._spec()
        ids = {v["id"]: v["state"] for v in r.data["verdicts"]}
        self.assertEqual(ids["hi-score-never-falls"], "unevidenced",
                         "nothing contradicted the rule — that is not a tick")
        self.assertGreaterEqual(r.data["summary"]["unevidenced"], 1)
        self.assertIn("GBSpec", r.content, "the remedy must name the call to add")

    def test_a_falsification_carries_a_repro_and_the_same_seed_reproduces_it(self):
        first = self._spec()
        cxs = first.data["counterexamples"]
        self.assertTrue(cxs)
        seq = cxs[0]["counterexample"]["sequence"]
        self.assertTrue(seq, "a falsification with no input sequence is an anecdote")
        self.assertTrue(all(int(s.get("frame", -1)) >= 0 for s in seq))
        self.assertIn(str(cxs[0]["counterexample"].get("shrunk_by", "")),
                      ("prefix-trim",), "the repro must say how it was minimised")
        again = self._spec()
        self.assertEqual([c["id"] for c in again.data["counterexamples"]],
                         [c["id"] for c in cxs],
                         "same seed, same schedules, same broken rule — a counterexample that does "
                         "not reproduce is not evidence")

    def test_deep_shrink_is_opt_in_bounded_and_bills_what_it_spent(self):
        r = self._spec(deep_shrink=True, max_replays=3)
        self.assertGreaterEqual(r.data["replays"], 1,
                                "deep shrinking re-runs the engine and must report the cost")
        self.assertLessEqual(r.data["replays"], 3, "the replay budget is a bound, not a suggestion")

    def test_a_game_that_reports_nothing_reports_unevidenced_not_green(self):
        proj = build_project(self.tmp / "silent", MAIN_SILENT)
        cli = make_cli(self.tmp / "silent", proj)
        r = cli.spec_check(scene="res://scenes/main.tscn", invariants=RULES[:2], trials=2,
                           seed=5, frames=48)
        self.assertFalse(r.ok)
        self.assertEqual(r.data["summary"]["passed"], 0)
        self.assertEqual(r.data["summary"]["unevidenced"], 2, r.content)
        self.assertNotIn("✓", r.content,
                         "no rule may be drawn as held when the game never reported on it")
        self.assertIn("GBSpec", r.content)

    def test_the_capture_lands_where_the_quality_bar_reads_it(self):
        r = self._spec()
        art = Path(r.data["artefact"])
        self.assertTrue(art.is_file(), "the lane that ran the pass writes the record")
        self.assertIn(".gamebuilder/spec", str(art))
        doc = json.loads(art.read_text(encoding="utf-8"))
        self.assertEqual(doc["seed"], 11)
        self.assertEqual(doc["summary"]["total"], len(RULES))
        for v in doc["verdicts"]:
            self.assertIn(v["state"], ("pass", "fail", "unevidenced"))

    def test_the_harness_names_an_action_the_engine_does_not_map(self):
        """A schedule pressing a non-existent action would "pass" a playtest of a control-less game."""
        proj = build_project(self.tmp / "ghost", MAIN_BUGGY)
        cli = make_cli(self.tmp / "ghost", proj)
        r = cli.spec_check(scene="res://scenes/main.tscn", invariants=RULES[:1], trials=1,
                           seed=3, frames=24,
                           steps=json.dumps([{"action": "fly", "frame": 4, "press": True}]))
        self.assertIn("does not map", r.content)


if __name__ == "__main__":
    unittest.main(verbosity=2)
