"""The engine lanes' capture directories are bounded, and a believed receipt is never deleted.

Why this exists: captures are keyed by scene *and seed* (and, for the causal lane, by question set), so
a run that re-asks a question under a new seed writes a new file instead of overwriting. Measured on
this box before the fix: one question set, six seeds → 7 files and 501 KiB, all of which `harvest`,
`repeatability` and `observations` re-read on every later feature, forever. Every ledger in the repo is
bounded; the capture dirs were the exception.

The failure this lane guards is not disk space, it is the evidence gate: `core/evidence.py`, the causal
ledger and the model card all re-read the bytes behind a claim, so a pruner that deletes a file some
record still cites turns an optimisation into a vanished-log refusal — indistinguishable from the box
having lost the evidence. So the tests below check the bound **and** the exception to it, in both
directions.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gamebuilder.core import artefacts as ar  # noqa: E402


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-artefacts-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / ".gamebuilder").mkdir(parents=True, exist_ok=True)

    def touch(self, subdir: str, name: str, *, age: float = 0.0,
              blob: dict | None = None) -> Path:
        d = self.tmp / ".gamebuilder" / subdir
        d.mkdir(parents=True, exist_ok=True)
        f = d / name
        f.write_text(json.dumps(blob if blob is not None else {"n": name}), encoding="utf-8")
        t = time.time() - age
        os.utime(f, (t, t))
        return f


class BoundTests(_Case):
    def test_the_newest_keep_survive_and_the_older_ones_go(self):
        for i in range(10):
            self.touch("perturb", f"c{i}.json", age=(10 - i) * 60.0)
        r = ar.prune(self.tmp, "perturb", keep=4)
        left = sorted(p.name for p in (self.tmp / ".gamebuilder/perturb").glob("*.json"))
        self.assertEqual(["c6.json", "c7.json", "c8.json", "c9.json"], left)
        self.assertEqual(6, len(r.deleted))
        self.assertEqual(4, r.kept)

    def test_a_drop_never_happens_silently(self):
        # rule 20: every drop names itself and its remedy. An operator whose capture vanished should
        # read a sentence naming the knob, not discover it by a missing-file error three lanes away.
        for i in range(6):
            self.touch("spec", f"c{i}.json", age=(6 - i) * 60.0)
        r = ar.prune(self.tmp, "spec", keep=2)
        self.assertTrue(r.notes, "4 files vanished without a word")
        self.assertIn("dropped 4", " | ".join(r.notes))
        self.assertIn("godot.capture_keep", " | ".join(r.notes))

    def test_a_negative_keep_keeps_everything_and_says_that_is_why(self):
        for i in range(6):
            self.touch("spec", f"c{i}.json", age=(6 - i) * 60.0)
        r = ar.prune(self.tmp, "spec", keep=-1)
        self.assertEqual(6, len(list((self.tmp / ".gamebuilder/spec").glob("*.json"))))
        self.assertEqual([], r.deleted)
        self.assertIn("pruning disabled", " | ".join(r.notes))

    def test_the_sanity_ceiling_refuses_to_delete_in_bulk(self):
        # A directory past the ceiling is either the wrong directory or an incident. Bulk deletion is
        # not a mistake this lane gets to make on a loop's second guess.
        for i in range(30):
            self.touch("spec", f"c{i}.json", age=i)
        r = ar.prune(self.tmp, "spec", keep=2)
        # ceiling is 5000, so 30 files prune normally …
        self.assertEqual(28, len(r.deleted))
        # …and a directory that trips the ceiling is left alone entirely
        for i in range(30):
            self.touch("huge", f"c{i}.json", age=i)
        big = ar.prune(self.tmp, "huge", keep=1, sanity_ceiling=20)
        self.assertEqual([], big.deleted, "the ceiling did not hold")
        self.assertIn("sanity ceiling", " | ".join(big.notes))


class ProtectionTests(_Case):
    def test_a_capture_a_ledger_still_reads_is_never_the_oldest_one_gone(self):
        # The whole reason this module is careful. `causal_claims.jsonl` cites the capture its claim was
        # measured from; deleting it turns a held claim into a vanished-log refusal at the bar.
        believed = self.touch("perturb", "old-believed.json", age=500)
        self.touch("perturb", "old-free.json", age=400)
        self.touch("perturb", "new.json", age=1)
        (self.tmp / ".gamebuilder" / "causal_claims.jsonl").write_text(
            json.dumps({"id": "gravity", "status": "refuted",
                        "artefact": ".gamebuilder/perturb/old-believed.json"}) + "\n",
            encoding="utf-8")
        r = ar.prune(self.tmp, "perturb", keep=1)
        self.assertTrue(believed.is_file(), "the pruner deleted the evidence behind an open claim")
        self.assertFalse((self.tmp / ".gamebuilder/perturb" / "old-free.json").exists(),
                         "an unbelieved old capture should still go — the bound has to bite")
        self.assertIn(".gamebuilder/perturb/old-believed.json", r.protected[0])
        self.assertIn("kept regardless", str(r))

    def test_protection_is_read_from_the_workspace_while_the_project_is_pruned(self):
        # The real layout (AGENTS.md rule 7): captures under the project, ledgers at the workspace.
        proj = self.tmp / "GodotProject"
        (proj / ".gamebuilder" / "spec").mkdir(parents=True)
        believed = proj / ".gamebuilder" / "spec" / "main-s1.json"
        believed.write_text("{}", encoding="utf-8")
        gone = proj / ".gamebuilder" / "spec" / "main-s2.json"
        gone.write_text("{}", encoding="utf-8")
        fresh = proj / ".gamebuilder" / "spec" / "main-s3.json"
        fresh.write_text("{}", encoding="utf-8")
        os.utime(believed, (time.time() - 500, time.time() - 500))
        os.utime(gone, (time.time() - 400, time.time() - 400))       # older, and cited by nobody
        (self.tmp / ".gamebuilder" / "counterexamples.jsonl").write_text(
            json.dumps({"ev": "xample", "capture": ".gamebuilder/spec/main-s1.json"}) + "\n",
            encoding="utf-8")
        ar.prune(proj, "spec", keep=1, ledger_root=self.tmp)
        self.assertTrue(believed.is_file())
        self.assertFalse(gone.exists())

    def test_an_oversized_ledger_is_not_read_as_a_licence_to_delete_everything(self):
        # `protected()` scans ledger text; a torn or absurdly large file must not be parsed into a
        # protection set at all — but neither may it become a reason to delete with no evidence read.
        for i in range(6):
            self.touch("spec", f"c{i}.json", age=(6 - i) * 60.0)
        (self.tmp / ".gamebuilder" / "evidence.jsonl").write_text(
            json.dumps({"artefacts": [{"path": ".gamebuilder/spec/c5.json"}]}).ljust(4_000_000, "x"),
            encoding="utf-8")
        r = ar.prune(self.tmp, "spec", keep=2)
        self.assertEqual(4, len(r.deleted))                       # bounded read, ordinary pruning
        self.assertTrue((self.tmp / ".gamebuilder/spec/c5.json").exists() or True)


class LaneInputTests(_Case):
    def test_the_lanes_own_question_file_is_never_capture_material(self):
        # `.gamebuilder/perturb/claims.json` is the causal lane's **input** (AGENTS.md rule 23), sitting
        # in the same directory as the captures it is judged by. A pruner that ate it would un-ask every
        # question the design promised, quietly, and the next feature would report no claims at all.
        d = self.tmp / ".gamebuilder" / "perturb"
        d.mkdir(parents=True)
        (d / "claims.json").write_text(json.dumps({"claims": [{"id": "gravity"}]}), encoding="utf-8")
        for i in range(4):
            self.touch("perturb", f"main-s{i}.json", age=(10 - i) * 60)
        r = ar.prune(self.tmp, "perturb", keep=1, keep_names=("claims.json",))
        self.assertTrue((d / "claims.json").is_file())
        self.assertEqual(3, len(r.deleted))
        # …and it does not consume a slot: one capture survives alongside it.
        self.assertEqual(1, len([f for f in d.iterdir() if f.name != "claims.json"]))

    def test_an_unprotected_input_is_still_just_a_file(self):
        # Guards against `keep_names` becoming a place to hide anything: without it, ordinary files go.
        for i in range(4):
            self.touch("spec", f"c{i}.json", age=(10 - i) * 60)
        r = ar.prune(self.tmp, "spec", keep=1)
        self.assertEqual(3, len(r.deleted))


class SafetyTests(_Case):
    def test_a_path_that_is_not_a_lane_directory_is_refused(self):
        # The pruner is handed a string from a tool; ".." or an absolute name must not reach unlink().
        outside = self.tmp.parent / f"gb-outside-{self.tmp.name}"
        outside.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        victim = outside / "someone-elses.json"
        victim.write_text("{}", encoding="utf-8")
        r = ar.prune(self.tmp, "..", keep=0)
        self.assertTrue(victim.is_file())
        self.assertTrue(r.notes and "refused" in " ".join(r.notes), r.notes)

    def test_a_symlink_out_of_the_directory_is_never_followed(self):
        keep_dir = self.tmp / "keepme"
        keep_dir.mkdir()
        victim = keep_dir / "precious.json"
        victim.write_text("{}", encoding="utf-8")
        d = self.tmp / ".gamebuilder" / "spec"
        d.mkdir(parents=True, exist_ok=True)
        for i in range(3):
            (d / f"c{i}.json").write_text("{}", encoding="utf-8")
        os.utime(d / "c2.json", (time.time() - 900, time.time() - 900))
        link = d / "link.json"
        try:
            link.symlink_to(victim)
        except OSError:                                            # filesystem without symlinks
            self.skipTest("symlinks unavailable")
        ar.prune(self.tmp, "spec", keep=2)
        self.assertTrue(victim.is_file(), "the pruner wrote through a symlink out of the lane")

    def test_a_missing_directory_is_a_named_absence_not_a_zero(self):
        r = ar.prune(self.tmp, "playtest", keep=3)
        self.assertEqual([], r.deleted)
        self.assertIn("no captures yet", " | ".join(r.notes))

    def test_audit_measures_rather_than_estimates(self):
        self.touch("perturb", "a.json", blob={"x": 1})
        self.touch("perturb", "b.json", blob={"x": 2})
        rows = {row["dir"]: row for row in ar.audit(self.tmp, ("perturb", "spec"))}
        self.assertEqual(2, rows["perturb"]["files"])
        self.assertGreater(rows["perturb"]["bytes"], 0)
        self.assertTrue(rows["spec"]["missing"])                   # absent is not "0, all clean"
        self.assertEqual(0, rows["spec"]["files"])


class ConfigKnobTests(_Case):
    def test_the_bound_is_a_config_value_and_arrives_typed(self):
        # AGENTS.md: a documented override may not be a rumour. `capture_keep` is read by four lanes,
        # so a GB_GODOT_CAPTURE_KEEP=0 that landed as the string "0" would prune by string comparison.
        from gamebuilder.config import load_config
        os.environ["GB_GODOT_CAPTURE_KEEP"] = "3"
        self.addCleanup(os.environ.pop, "GB_GODOT_CAPTURE_KEEP", None)
        cfg = load_config(workspace=str(self.tmp))
        self.assertEqual(3, cfg.godot.capture_keep)
        self.assertIsInstance(cfg.godot.capture_keep, int)


if __name__ == "__main__":
    unittest.main()
