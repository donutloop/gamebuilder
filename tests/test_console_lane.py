"""The operator's console: the live view answers its questions from artefacts, or says unknown.

`/status` is the one thing an operator types into a run they are watching at 04:00. The answers come
from sources that are already believed elsewhere — the beat (`core/activity.py`, checked against
`/proc` and its own age), the team's cost ledger, the roadmap, the run log, the host probe, the one
GPU seat — and every read that fails is *said* as unknown. The two failure modes this file keeps shut
are the two this repository has been bitten by repeatedly: a display line that manufactures its
subject (a flattering zero about a thing nobody measured), and a screen that becomes a gate.
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.console import Console, render                       # noqa: E402
from gamebuilder.core.activity import ActivityJournal                 # noqa: E402
from gamebuilder.core.metrics import RunMetrics                       # noqa: E402
from gamebuilder.core.roadmap import Roadmap                           # noqa: E402
from gamebuilder.input_lane import SteerPrompt                         # noqa: E402
from gamebuilder.runlog import RunLog                                  # noqa: E402


class _Ap:
    """A stand-in with the two read-only attributes the console asks about."""

    def __init__(self, ledger=None):
        self.ledger = ledger
        self.outcomes: list = []
        self._role_deadline_left = 240.0
        self._role_minutes = 11.67


class ConsoleLaneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-console-"))
        self.ws = self.tmp / "game"
        (self.ws / ".gamebuilder").mkdir(parents=True)

    def _journal(self):
        return ActivityJournal(self.ws, clock=time.time)

    def _console(self, runlog=None, metrics=None, ap=None):
        return Console(workspace=self.ws, runlog=runlog,
                       autopilot=lambda: ap, metrics=lambda: metrics)

    # --------------------------------------------------------------------- run
    def test_a_fresh_beat_is_reported_as_work_with_its_role_feature_and_clock(self):
        j = self._journal()
        j.run_opened(mode="new", seed="3d neon snake", workspace=self.ws)
        j.feature(seq=1, feature_id="add-grid-movement", title="Add grid-locked movement")
        j.role_started("engineer", "Add grid-locked movement")
        j.tool_started("godot_cli_test", {"only": "tests/test_boot.gd"})
        con = self._console(ap=_Ap())
        blob = "\n".join(con.lines())
        self.assertIn("run:", blob)
        self.assertIn("engineer", blob)
        self.assertIn("add-grid-movement", blob)
        self.assertIn("godot_cli_test", blob)
        self.assertIn("session clock 240s of 700s", blob,
                      "the denominator that kills sessions at round seconds has to be visible")

    def test_a_dead_beat_reads_as_went_quiet_and_never_as_working(self):
        j = self._journal()
        j.run_opened(mode="new", seed="s", workspace=self.ws)
        j.role_started("engineer", "x")
        # Rewind the beat beyond the stale window: the process is gone, the claim is an anecdote.
        beat = self.ws / ".gamebuilder" / "live" / "beat.json"
        rows = [json.loads(l) for l in beat.read_text().splitlines() if l.strip()]
        row = rows[-1] if rows else {}
        self.assertTrue(row, "the journal should have written a beat")
        for k in ("ts", "updated", "at", "started", "tool_started"):
            if k in row:
                row[k] = time.time() - 4000.0
        beat.write_text(json.dumps(row))
        con = self._console(ap=_Ap())
        blob = "\n".join(con.lines())
        self.assertIn("went quiet", blob, blob)
        self.assertNotIn("run: running", blob,
                         "a run whose process is gone may not be displayed as working")

    def test_no_live_record_at_all_is_a_named_absence_not_zero_activity(self):
        con = self._console(ap=_Ap())
        blob = "\n".join(con.lines())
        self.assertIn("unknown", blob, blob)
        self.assertIn("no live record", blob, blob)

    # -------------------------------------------------------------------- cost
    def test_the_ledger_row_is_quoted_and_an_unbilled_endpoint_says_unknown(self):
        m = RunMetrics(self.ws / ".gamebuilder" / "run_metrics.jsonl")
        m.role(feature="f", role="engineer", ok=True, turns=9, tool_calls=21,
               calls=["fs_read"] * 18 + ["fs_write"] * 3, tokens=None, wall_s=300.0)
        m.feature(feature="f", title="t", status="failed", turns=9, tool_calls=21,
                  wall_s=300.0, tokens=None)
        blob = "\n".join(self._console(metrics=m, ap=_Ap()).lines())
        self.assertIn("spent:", blob)
        self.assertIn("tokens unknown — the endpoint reported no usage", blob,
                      "a live terminal that prints `N tok` and a screen that prints `0` is two "
                      "voices for one fact, and the zero is the lie")
        self.assertIn("18 read(s)", blob, "reads are the number that says whether the brief earned it")

    def test_no_ledger_yet_is_unknown_and_not_a_flattering_zero(self):
        blob = "\n".join(self._console(metrics=None, ap=_Ap()).lines())
        self.assertIn("spent: unknown", blob, blob)

    # ------------------------------------------------------------------- queue
    def test_the_queue_line_names_what_comes_next(self):
        rm = Roadmap(self.ws / ".gamebuilder" / "roadmap.json")
        rm.add("Add grid-locked movement", verify="godot_cli_test", priority=1)
        blob = "\n".join(self._console(ap=_Ap(ledger=rm)).lines())
        self.assertIn("queue:", blob)
        self.assertIn("Add grid-locked movement", blob)

    def test_an_empty_queue_says_so_rather_than_printing_zero_quietly(self):
        rm = Roadmap(self.ws / ".gamebuilder" / "roadmap.json")
        blob = "\n".join(self._console(ap=_Ap(ledger=rm)).lines())
        self.assertIn("nothing queued", blob, blob)

    # ---------------------------------------------------------------- refused
    def test_refusals_reach_the_screen_with_their_kind(self):
        rl = RunLog(self.ws, session="con", enabled=True)
        rl.event("tool refused", level="warning", kind="sandbox", tool="fs_grep",
                 text="read outside workspace is not allowed: /gamebuilder")
        rl.close(reason="test")
        blob = "\n".join(self._console(runlog=rl, ap=_Ap()).lines())
        self.assertIn("refused:", blob)
        self.assertIn("[sandbox]", blob)
        self.assertIn("outside workspace", blob)

    def test_a_routine_info_line_is_not_presented_as_a_refusal(self):
        rl = RunLog(self.ws, session="con2", enabled=True)
        rl.event("role closed", level="info", tool="fs_read", text="qa done")
        rl.close(reason="test")
        blob = "\n".join(self._console(runlog=rl, ap=_Ap()).lines())
        self.assertNotIn("refused:", blob, blob)

    def test_the_box_line_reports_the_probes_it_actually_read(self):
        blob = "\n".join(self._console(ap=_Ap()).lines())
        self.assertIn("box:", blob)
        self.assertIn("mem", blob)
        self.assertIn("seat", blob)
        self.assertNotIn("mem 0.0GiB", blob,
                         "an unreadable probe is unknown, never a zero that reads as a full box")

    # ------------------------------------------------------------------ power
    def test_the_console_may_never_gate_bill_or_widen_a_role(self):
        """It renders; it decides nothing — checked on the **ast**, because a later
        `from .core import quality` is exactly how a display line becomes a way to stop shipping,
        and a substring scan would only ever catch the docstring that promises it won't."""
        import ast

        tree = ast.parse((ROOT / "gamebuilder" / "console.py").read_text(encoding="utf-8"))
        imported: set[str] = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom):
                imported.add((n.module or "").split(".")[-1])
            elif isinstance(n, ast.Import):
                imported |= {a.name.split(".")[-1] for a in n.names}
        forbidden = {"registry", "quality", "acceptance", "evidence", "architecture", "adr",
                     "counterfactual", "invariants", "agent", "factory", "autopilot"}
        self.assertFalse(imported & forbidden,
                         f"the console reached for a gate or a toolkit: {imported & forbidden}")
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        for word in ("allow_only", "QualityBar", "settle", "ToolRegistry", "veto"):
            self.assertNotIn(word, attrs | names, f"the console grew a hand: {word}")

    def test_the_input_lane_still_owns_the_keyboard_and_no_permission(self):
        # The console is injected as a *reader*; the lane's own rule survives the richer screen.
        import ast

        tree = ast.parse((ROOT / "gamebuilder" / "input_lane.py").read_text(encoding="utf-8"))
        imported = {(n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertFalse([m for m in imported if "tools" in m or m.endswith("agent")],
                         f"the keyboard may not reach the toolkit: {imported}")
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        self.assertNotIn("allow_only", attrs | names,
                         "the input lane must not be able to widen a role — the docstring may "
                         "name the rule, the code may not touch it")

    def test_status_prints_the_console_and_the_lanes_own_receipt_line(self):
        from gamebuilder.core.steer import SteerInbox

        m = RunMetrics(self.ws / ".gamebuilder" / "m.jsonl")
        m.role(feature="f", role="qa", ok=True, turns=3, tool_calls=4, tokens=1200, wall_s=9.0)
        con = self._console(metrics=m, ap=_Ap())
        out: list[str] = []
        lane = SteerPrompt(self.ws, SteerInbox(self.ws), stdout=_Sink(out),
                           status=con.render, enabled=True)
        lane._buf = "/status"
        lane._submit()
        blob = "".join(out)
        self.assertIn("spent:", blob, "the console did not reach the terminal")
        self.assertIn("queued", blob, "the lane's own queue fact must still be said")
        self.assertIn("you posted 0", blob, blob)

    def test_a_console_that_raises_degrades_to_the_queue_and_says_why(self):
        from gamebuilder.core.steer import SteerInbox

        def boom() -> str:
            raise RuntimeError("probe exploded")

        out: list[str] = []
        lane = SteerPrompt(self.ws, SteerInbox(self.ws), stdout=_Sink(out),
                           status=boom, enabled=True)
        lane._buf = "/status"
        lane._submit()
        blob = "".join(out)
        self.assertIn("console unreadable", blob)
        self.assertIn("probe exploded", blob,
                      "a display failure that is not named is the silent console again")
        self.assertIn("queued", blob, "the queue is the one fact the lane can always answer")

    def test_render_is_a_pure_function_of_the_facts_it_is_handed(self):
        self.assertEqual(render({"run": "idle", "spent": "", "box": "mem 12.0GiB"}),
                         ["run: idle", "box: mem 12.0GiB"])


class _Sink:
    def __init__(self, into: list[str]) -> None:
        self.into = into

    def write(self, text: str) -> int:
        self.into.append(text)
        return len(text)

    def flush(self) -> None:
        pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
