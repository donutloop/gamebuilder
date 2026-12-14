"""M-SNAPSHOT: the whole-project undo button, checked against a real git.

The scenario this exists for is the one that ends a build session: the agent rewrites a hundred
files, the project is now worse, and there is no way back. `git stash` does not solve it — stash
ignores untracked files, which is precisely where the new scripts and assets live — and
`git reset --hard`/`git clean` are blocked by the guard on purpose.

So these run the real binary against a real repo (git is not mocked: a checkpoint lane that only
works against a fake is not a safety net), and assert the properties that make it safe to hand to an
unattended loop:

* the checkpoint captures tracked **and** untracked content, and does not move HEAD or stage anything;
* rollback restores the tree, but only ever to a checkpoint this project *recorded*;
* the pre-rollback state is itself checkpointed, so a wrong revert has its own undo;
* the loop's own audit trail (`.gamebuilder/**`) is never rollback material.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gamebuilder.caps import Caps
from gamebuilder.config import load_config
from gamebuilder.safety.guard import Guard, Tier
from gamebuilder.safety.sandbox import SafetyViolation, WorkspaceJail
from gamebuilder.tools.git_manager import GitManager, is_bookkeeping, specs

HAS_GIT = shutil.which("git") is not None


def make_manager(tmp: Path) -> GitManager:
    cfg = load_config(workspace=tmp)
    return GitManager(cfg, Caps(cfg, tmp), WorkspaceJail(tmp),
                      Guard(extra_deny=tuple(cfg.safety.extra_deny),
                            allow_shell=cfg.safety.allow_shell,
                            allow_push=cfg.safety.allow_push), None)


def git(tmp: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(tmp), capture_output=True, text=True,
                          check=True).stdout.strip()


@unittest.skipUnless(HAS_GIT, "no git binary on this host")
class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-snap-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        git(self.tmp, "init", "-q")
        git(self.tmp, "config", "user.email", "gb@test")
        git(self.tmp, "config", "user.name", "gb")
        (self.tmp / "project.godot").write_text("[application]\n", encoding="utf-8")
        (self.tmp / "scripts").mkdir()
        (self.tmp / "scripts" / "player.gd").write_text("func jump(): pass\n", encoding="utf-8")
        git(self.tmp, "add", "-A")
        git(self.tmp, "commit", "-qm", "init")
        # the thing a checkpoint must not forget: work nobody has staged yet
        (self.tmp / "scripts" / "enemy.gd").write_text("class_name Enemy\n", encoding="utf-8")
        self.gm = make_manager(self.tmp)

    # ---------------------------------------------------------------- taking one
    def test_a_checkpoint_freezes_untracked_work_not_only_what_was_staged(self):
        """`git stash` ignores untracked files; the new script is exactly what must survive."""
        res = self.gm.checkpoint("before the enemy refactor")
        self.assertTrue(res.ok, res.error)
        self.assertIn("cp-000001", res.content)
        self.assertEqual(res.data["files"], 3,
                         "project.godot, player.gd and the *untracked* enemy.gd")
        _, listed, _ = self.gm._git(["ls-tree", "-r", "--name-only", res.data["sha"]], check=False)
        self.assertIn("scripts/enemy.gd", listed,
                      "an untracked new script is exactly what `git stash` would have lost")
        self.assertNotIn(".gamebuilder/", listed,
                         "the audit trail is not project content and must not be snapshot material")

    def test_taking_a_checkpoint_never_moves_HEAD_and_never_stages_anything(self):
        head_before = git(self.tmp, "rev-parse", "HEAD")
        res = self.gm.checkpoint("snapshot")
        self.assertTrue(res.ok)
        self.assertEqual(git(self.tmp, "rev-parse", "HEAD"), head_before,
                         "a checkpoint is not a commit; HEAD must not move")
        staged = git(self.tmp, "diff", "--cached", "--name-only")
        self.assertEqual(staged, "", "the operator's index is not ours to fill")

    def test_the_scratch_index_does_not_leak_into_the_artefacts_dir(self):
        for _ in range(3):
            self.gm.checkpoint("loop")
        leftovers = list((self.tmp / ".gamebuilder" / "git").glob("ckpt-index-*"))
        self.assertEqual(leftovers, [], f"scratch indexes left behind: {leftovers}")

    def test_the_registry_records_who_what_and_how_much(self):
        self.gm.checkpoint("shader rewrite")
        rows = self.gm._checkpoint_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "cp-000001")
        self.assertEqual(rows[0]["label"], "shader rewrite")
        self.assertTrue(rows[0]["dirty"], "the untracked enemy.gd makes the worktree differ from HEAD")
        self.assertGreaterEqual(rows[0]["files"], 3)

    def test_a_torn_registry_line_is_skipped_without_erasing_the_history(self):
        self.gm.checkpoint("one")
        log = self.gm._checkpoint_log()
        with log.open("a", encoding="utf-8") as fh:
            fh.write('{"id": "cp-000002", "sha": "tru\n')       # a crash mid-append
        self.gm.checkpoint("three")
        rows = self.gm._checkpoint_rows()
        self.assertEqual([r["label"] for r in rows], ["one", "three"])
        listed = self.gm.checkpoints()
        self.assertTrue(listed.ok)
        self.assertIn("three", listed.content)

    # ---------------------------------------------------------------- going back
    def test_rollback_restores_tracked_content_and_keeps_an_undo(self):
        self.gm.checkpoint("before the bad refactor")
        (self.tmp / "scripts" / "player.gd").write_text("this is not valid gdscript at all\n",
                                                        encoding="utf-8")
        res = self.gm.rollback(reason="the refactor went sideways")
        self.assertTrue(res.ok, res.error)
        self.assertEqual((self.tmp / "scripts" / "player.gd").read_text(encoding="utf-8"),
                         "func jump(): pass\n")
        self.assertEqual(res.data["undo"], "cp-000002",
                         "the state before the rollback must itself be restorable")
        # and the undo really is the pre-rollback state, not a copy of the target
        _, listed, _ = self.gm._git(["ls-tree", "-r", "--name-only",
                                     f"cp-does-not-matter"], check=False)
        rows = self.gm._checkpoint_rows()
        pre = next(r for r in rows if r["id"] == "cp-000002")
        _, body, _ = self.gm._git(["show", f"{pre['sha']}:scripts/player.gd"], check=False)
        self.assertIn("not valid gdscript", body,
                      "undo must be able to put the broken state back — otherwise it is not an undo")

    def test_rollback_refuses_a_sha_nobody_recorded(self):
        self.gm.checkpoint("real one")
        res = self.gm.rollback(to="deadbeefcafe1234")
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "unknown-checkpoint")
        self.assertIn("git_checkpoints", res.hint)            # the hint names the sanctioned route
        self.assertNotIn("gamebuilder snapshot", res.hint,
                        "the hint must not send the model to a command the parser deleted")
        self.assertIn("func jump", (self.tmp / "scripts" / "player.gd").read_text(),
                      "a refused rollback must not have touched anything")

    def test_rollback_with_no_checkpoint_at_all_is_a_refusal_not_a_noop(self):
        res = self.gm.rollback()
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "no-checkpoint")
        self.assertIn("git_checkpoint", res.hint)

    def test_a_checkpoint_that_gc_collected_is_reported_as_no_longer_a_way_back(self):
        self.gm.checkpoint("will be collected")
        log = self.gm._checkpoint_log()
        rows = self.gm._checkpoint_rows()
        row = dict(rows[0], sha="0123456789abcdef0123456789abcdef01234567")
        log.write_text(json.dumps(row) + "\n", encoding="utf-8")
        res = self.gm.rollback(to="cp-000001")
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "checkpoint-gone")
        self.assertIn("nothing was restored", res.error)
        listing = self.gm.checkpoints().content
        self.assertIn("OBJECT GONE", listing)               # the listing tells you before you need it

    def test_rollback_refuses_when_the_current_state_cannot_be_saved_first(self):
        """The rule that keeps this tool from being data loss: no undo checkpoint, no rollback."""
        self.gm.checkpoint("good state")
        (self.tmp / "scripts" / "player.gd").write_text("BROKEN\n", encoding="utf-8")
        original = self.gm.checkpoint

        def failing(label: str = ""):
            from gamebuilder.tools.base import ToolResult
            return ToolResult(False, error="object store is read only", kind="checkpoint-failed")

        self.gm.checkpoint = failing                          # type: ignore[assignment]
        res = self.gm.rollback(to="")
        self.gm.checkpoint = original                           # type: ignore[assignment]
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "rollback-blocked")
        self.assertIn("could not be checkpointed", res.error)
        self.assertEqual((self.tmp / "scripts" / "player.gd").read_text(encoding="utf-8"), "BROKEN\n",
                         "a refused rollback must leave the tree exactly as it found it")

    def test_files_created_after_the_checkpoint_survive_unless_told_otherwise(self):
        self.gm.checkpoint("base")
        (self.tmp / "scripts" / "idea.gd").write_text("new\n", encoding="utf-8")
        self.gm.rollback()
        self.assertTrue((self.tmp / "scripts" / "idea.gd").is_file(),
                        "silently deleting work an agent did after the checkpoint is unforgivable")

    def test_remove_new_deletes_later_files_but_never_the_audit_trail(self):
        """The ledger, the checkpoints registry and the engine logs are not rollback material."""
        self.gm.checkpoint("base")
        (self.tmp / "scripts" / "idea.gd").write_text("new\n", encoding="utf-8")
        evid = self.tmp / ".gamebuilder" / "evidence.jsonl"
        evid.parent.mkdir(parents=True, exist_ok=True)
        evid.write_text('{"id":"ev-000001"}\n', encoding="utf-8")
        res = self.gm.rollback(remove_new=True)
        self.assertTrue(res.ok, res.error)
        self.assertFalse((self.tmp / "scripts" / "idea.gd").exists(), "asked to remove, removed")
        self.assertTrue(evid.is_file(), "deleting the receipt after the claim is the tamper case")
        self.assertTrue(self.gm._checkpoint_log().is_file(),
                        "the rollback may not delete the very registry that makes it undoable")
        self.assertIn("kept", res.content)

    def test_the_guard_still_blocks_the_destructive_git_even_through_this_lane(self):
        """Rollback must not become the workaround for `reset --hard` / `clean -fd`."""
        with self.assertRaises(SafetyViolation):
            self.gm._git(["reset", "--hard", "HEAD"])
        with self.assertRaises(SafetyViolation):
            self.gm._git(["clean", "-fd"])
        self.assertIn("reset --hard", " ".join(self.gm.blocked).lower())
        self.assertIn("clean -fd", " ".join(self.gm.blocked).lower())

    def test_a_repo_with_no_commits_yet_is_still_freezable(self):
        """A fresh `gamebuilder init` workspace has no HEAD; the net must exist from turn one."""
        fresh = Path(tempfile.mkdtemp(prefix="gb-snap-fresh-"))
        self.addCleanup(lambda: shutil.rmtree(fresh, ignore_errors=True))
        (fresh / "scripts").mkdir()
        (fresh / "scripts" / "only.gd").write_text("first draft\n", encoding="utf-8")
        gm = make_manager(fresh)
        res = gm.checkpoint("first freeze")
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.data["files"], 1)
        _, listed, _ = gm._git(["ls-tree", "-r", "--name-only", res.data["sha"]], check=False)
        self.assertIn("scripts/only.gd", listed)


@unittest.skipUnless(HAS_GIT, "no git binary on this host")
class SnapshotPermissionTests(unittest.TestCase):
    """Rollback is RISK: never automatic. An unattended loop reverts only through its own lane."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-snap-perm-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        git(self.tmp, "init", "-q")
        git(self.tmp, "config", "user.email", "gb@test")
        git(self.tmp, "config", "user.name", "gb")
        (self.tmp / "a.txt").write_text("x\n", encoding="utf-8")
        git(self.tmp, "add", "-A")
        git(self.tmp, "commit", "-qm", "init")
        self.gm = make_manager(self.tmp)

    def _spec(self, name: str):
        cfg = load_config(workspace=self.tmp)
        gm = GitManager(cfg, Caps(cfg, self.tmp), WorkspaceJail(self.tmp), Guard(), None)
        return next(s for s in specs(gm) if s.name == name)

    def test_checkpoint_is_auto_and_rollback_is_risk(self):
        self.assertEqual(self._spec("git_checkpoint").tier, Tier.WRITE)
        self.assertEqual(self._spec("git_checkpoints").tier, Tier.READ)
        self.assertEqual(self._spec("git_rollback").tier, Tier.RISK)

    def test_rollback_never_runs_unattended_even_with_full_permission(self):
        g = Guard()
        self.assertTrue(g.needs_approval(Tier.RISK, auto_approve=True),
                        "RISK is never automatic — that is the line the jail and deny-list lean on")

    def test_the_tool_advertises_what_it_actually_does(self):
        spec = self._spec("git_rollback")
        blob = spec.description + spec.when_to_use
        self.assertIn("checkpoints the current state", blob)
        self.assertIn("overwrites the working tree", blob)


class DiffEvidenceTests(unittest.TestCase):
    """`git diff` is the reviewer's headline evidence, and it never showed new files at all.

    Plain `git diff` compares the index with the worktree, so a feature whose work is *new files* —
    every feature that adds a script, and the first feature of a project outright — presented an empty
    diff, and the reviewer concluded "no code changes were made" and blocked the commit while the
    engineer was holding the files that proved otherwise.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-diff-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        git(self.tmp, "init", "-q")
        git(self.tmp, "config", "user.email", "gb@test")
        git(self.tmp, "config", "user.name", "gb")
        (self.tmp / "main.gd").write_text("extends Node3D\n", encoding="utf-8")
        git(self.tmp, "add", "-A")
        git(self.tmp, "commit", "-qm", "init")
        self.gm = make_manager(self.tmp)

    def test_new_files_are_reported_as_the_change_instead_of_no_changes(self):
        (self.tmp / "pickup.gd").write_text("extends Node2D\n", encoding="utf-8")
        (self.tmp / ".gamebuilder").mkdir()
        (self.tmp / ".gamebuilder" / "roadmap.json").write_text("{}", encoding="utf-8")
        res = self.gm.diff()
        self.assertTrue(res.ok)
        self.assertIn("pickup.gd", res.content)
        self.assertIn("untracked", res.content)
        self.assertNotIn("roadmap.json", res.content,
                         "the loop's own bookkeeping is not the author's change")
        self.assertNotIn("(no changes)", res.content)

    def test_a_modified_file_still_comes_through_as_a_diff(self):
        (self.tmp / "main.gd").write_text("extends Node3D\n# scored\n", encoding="utf-8")
        res = self.gm.diff()
        self.assertIn("+", res.content)
        self.assertIn("main.gd", res.content)
        self.assertNotIn("untracked file(s)", res.content)

    def test_a_new_directory_expands_to_files_not_one_collapsed_name(self):
        """`git status --porcelain` collapses a new tree to `GodotProject/`; the reviewer needs files.

        The live reviewer's own words about the collapsed form: "insufficient to verify the feature
        implementation; I need to inspect the actual files" — which is twenty tool calls of ls/read
        that the supervisor could have handed over.
        """
        d = self.tmp / "GodotProject"
        (d / ".godot").mkdir(parents=True)
        (d / "scripts").mkdir()
        (d / "scripts" / "main.gd").write_text("extends Node3D\n", encoding="utf-8")
        (d / ".godot" / "cache.bin").write_text("x", encoding="utf-8")
        res = self.gm.diff()
        self.assertIn("GodotProject/scripts/main.gd", res.content)
        self.assertNotIn(".godot", res.content, "the engine's cache is not the author's change")
        self.assertIn("new project", res.content)

    def test_the_loop_bookkeeping_never_reads_as_the_feature(self):
        (self.tmp / ".gamebuilder").mkdir()
        (self.tmp / ".gamebuilder" / "lessons.json").write_text("{}", encoding="utf-8")
        (self.tmp / ".qabuilder").mkdir()
        (self.tmp / ".qabuilder" / "frame.png").write_text("x", encoding="utf-8")
        res = self.gm.diff()
        self.assertNotIn("lessons.json", res.content)
        self.assertNotIn("frame.png", res.content)

    def test_a_truly_clean_tree_says_so(self):
        res = self.gm.diff()
        self.assertTrue(res.ok)
        self.assertEqual(res.content, "(no changes)")

    def test_a_staged_instrument_is_not_the_authors_change(self):
        """The harness's own scratch, once staged, must not reach the reviewer as the author's work.

        On snake_13122026 the loop staged `tools/gb_eval_gen.gd` (which every eval pass rewrites),
        and the reviewer was handed the box's scratch as the change and blocked the feature on a file
        the author is not even allowed to edit (rule 40's instrument gate). The untracked path always
        filtered bookkeeping; the tracked path now does too, and says how much it hid.
        """
        (self.tmp / "tools").mkdir()
        (self.tmp / "tools" / "gb_eval_gen.gd").write_text("extends SceneTree\n", encoding="utf-8")
        git(self.tmp, "add", "-A")
        git(self.tmp, "commit", "-qm", "instrument")
        (self.tmp / "main.gd").write_text("extends Node3D\n# scored\n", encoding="utf-8")
        (self.tmp / "tools" / "gb_eval_gen.gd").write_text("extends SceneTree\n# regenerated\n",
                                                           encoding="utf-8")
        res = self.gm.diff()
        self.assertTrue(res.ok)
        self.assertIn("main.gd", res.content, "the author's change must still come through")
        self.assertNotIn("gb_eval_gen.gd", res.content,
                         "the harness's scratch is not the author's change")
        self.assertIn("bookkeeping", res.content, "the filter says what it hid")

    def test_the_filter_only_drops_what_it_can_name_as_bookkeeping(self):
        """A tracked file the filter does not recognise as bookkeeping is kept, however unusual its
        name: a filter that drops what it cannot identify is a filter that can hide the author's
        work, and the reviewer's evidence budget is the one place that must never lose a real file
        to a heuristic. A block whose path cannot be read at all is kept for the same reason."""
        diff = ("diff --git a/weird b/weird\n"
                "--- a/weird\n+++ b/weird\n@@ -1 +1 @@\n-a\n+b\n")
        kept, hidden = GitManager._filter_bookkeeping(diff.splitlines())
        self.assertEqual(hidden, 0)
        self.assertIn("+b", kept)
        # a block with no readable path at all is kept, not dropped
        kept2, hidden2 = GitManager._filter_bookkeeping(["garbage", "not a diff"])
        self.assertEqual(hidden2, 0)
        self.assertEqual(kept2, ["garbage", "not a diff"])

    def test_a_staged_source_file_is_visible_to_the_reviewer(self):
        """The engineer stages (`git_add` is in the toolkit); the reviewer must still see the code.

        Plain `git diff` compares the worktree with the *index*, so a staged file whose worktree
        matches its staged copy is invisible — and on `snake_13122026_A` that blind spot was the
        whole run: 59 reviewer sessions each answered "no actual implementation files are staged",
        zero commits, 39 failed features, while the implementation sat in the index the whole time.
        The tracked side must diff against HEAD, which carries staged and unstaged together.
        """
        (self.tmp / "snake.gd").write_text("class_name Snake\nextends Node3D\nfunc turn(d):\n\tpass\n",
                                           encoding="utf-8")
        git(self.tmp, "add", "snake.gd")                 # staged, never committed
        res = self.gm.diff()
        self.assertTrue(res.ok)
        self.assertIn("snake.gd", res.content)
        self.assertIn("+class_name Snake", res.content,
                      "a staged file is the change — its content must reach the reviewer")
        self.assertNotIn("(no changes)", res.content)

    def test_staged_source_plus_later_doc_edits_still_shows_the_source(self):
        """The exact shape of the run: source staged, then the loop edits its own docs.

        The doc edits make the worktree-vs-index diff *non-empty*, so the old empty-diff fallback
        never fired and the reviewer's entire evidence was the docs — "the diff contains only
        bookkeeping/log files" was a correct reading of what it was handed.
        """
        (self.tmp / "snake.gd").write_text("class_name Snake\nextends Node3D\n", encoding="utf-8")
        git(self.tmp, "add", "snake.gd")
        (self.tmp / "STATE.md").write_text("working on it\n", encoding="utf-8")
        git(self.tmp, "add", "STATE.md")
        (self.tmp / "STATE.md").write_text("working on it — staged the input handling\n",
                                           encoding="utf-8")   # worktree edit after staging
        res = self.gm.diff()
        self.assertIn("snake.gd", res.content, "the staged implementation must not hide behind a doc edit")
        self.assertIn("+class_name Snake", res.content)
        self.assertIn("STATE.md", res.content, "the unstaged doc edit still comes through")

    def test_untracked_files_join_a_nonempty_tracked_diff(self):
        """A new file beside a real change is part of the change, not a footnote.

        The old fallback fired only when the tracked diff was *completely* empty, so a feature that
        modified one tracked file and added a new one showed the reviewer half of itself.
        """
        (self.tmp / "main.gd").write_text("extends Node3D\n# scored now\n", encoding="utf-8")
        (self.tmp / "bonus.gd").write_text("extends Node3D\n# brand new\n", encoding="utf-8")
        res = self.gm.diff()
        self.assertIn("main.gd", res.content)
        self.assertIn("bonus.gd", res.content, "the new file joins the tracked diff, it does not replace it")
        self.assertIn("+extends Node3D", res.content)


class UnbornDiffEvidenceTests(unittest.TestCase):
    """A project before its first commit: the reviewer must be shown the code, not a file listing.

    This is the bug that ate 26 hours and ~40M tokens on a real run of `gamebuilder autodiscovery`
    against a snake project on this box. The repository never got a first commit, so `git diff` was
    empty *by construction* and the tool fell back to listing untracked paths in git's own alphabetical
    order, cut at 60. `GodotProject/.gamebuilder/verdicts/*.json` sorts before `GodotProject/scripts/`,
    so the reviewer's entire evidence was 60 lines of the loop's own bookkeeping and the seven `.gd`
    files were never shown at all. Its verdict — "the diff contains only build artifacts and metadata,
    I cannot verify the implementation" — was a correct reading of what it was handed, and the loop
    answered by buying another four-to-seven sessions and asking again.

    The circular dependency made it unbreakable: the reviewer wanted the code in the diff, the code
    could only appear in the diff after the first commit, and the commit needed the reviewer.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-unborn-"))
        git(self.tmp, "init", "-q")
        git(self.tmp, "config", "user.email", "gb@test")
        git(self.tmp, "config", "user.name", "gb")
        self.gm = make_manager(self.tmp)

    def _godot_tree(self, verdicts: int = 3):
        proj = self.tmp / "GodotProject"
        (proj / "scripts").mkdir(parents=True)
        (proj / "scenes").mkdir(parents=True)
        (proj / ".godot").mkdir(parents=True)
        (proj / ".godot" / "cache.bin").write_bytes(b"\0\1\2")
        (proj / "project.godot").write_text("[application]\n", encoding="utf-8")
        (proj / "scripts" / "main.gd").write_text("extends Node3D\nfunc _ready():\n\tprint(1)\n",
                                                  encoding="utf-8")
        (proj / "scripts" / "snake.gd").write_text("class_name Snake\nextends Node3D\n",
                                                   encoding="utf-8")
        (proj / "scenes" / "main.tscn").write_text('[gd_scene format=3]\n', encoding="utf-8")
        v = proj / ".gamebuilder" / "verdicts"
        v.mkdir(parents=True)
        for i in range(verdicts):
            (v / f"verdict-lint-{i}.json").write_text('{"exit": 0}', encoding="utf-8")
        return proj

    def test_the_code_is_actually_shown_when_there_is_no_commit_yet(self):
        self._godot_tree()
        res = self.gm.diff()
        self.assertTrue(res.ok)
        self.assertTrue(res.data["unborn_head"], "say it, do not let '(no tracked changes)' imply it")
        self.assertIn("+++ b/GodotProject/scripts/main.gd", res.content,
                      "the reviewer's own parser wants a real diff header, not a filename")
        self.assertIn("+extends Node3D", res.content, "content, not names — a name cannot be judged")
        self.assertIn("no commits", res.content)

    def test_bookkeeping_can_never_eat_the_whole_evidence_budget(self):
        """200 of the loop's own verdict files must not bury the one file the author wrote."""
        self._godot_tree(verdicts=200)
        res = self.gm.diff()
        self.assertIn("+class_name Snake", res.content)
        self.assertNotIn("verdict-lint", res.content,
                         "the loop's receipts are not the author's change — hidden by name, counted in "
                         "the open")
        self.assertGreater(res.data["untracked_bookkeeping_hidden"], 100)
        self.assertGreaterEqual(res.data["untracked_code_shown"], 3)

    def test_a_nested_bookkeeping_directory_is_bookkeeping_however_deep_it_sits(self):
        """The old filter was anchored to the repo root, which is the whole reason this was invisible."""
        self._godot_tree()
        self.assertTrue(is_bookkeeping("GodotProject/.gamebuilder/verdicts/v.json"))
        self.assertTrue(is_bookkeeping(".gamebuilder/lessons.json"))
        self.assertFalse(is_bookkeeping("GodotProject/scripts/main.gd"))

    def test_the_harnesss_own_scratch_is_not_the_authors_work_either(self):
        """Same rule as the livelock digest (rule 19) and the capture pruner (rule 27), one level up.

        `godot_cli_eval` rewrites `tools/gb_eval_gen.gd` with the snippet it is about to run and the
        api pass leaves `tools/gb_api_out.json` beside it. In the observed run the reviewer was handed
        those bytes among the `.gd` files — and a reviewer that spends its evidence budget on the
        instrument is a reviewer that refuses the feature for having changed nothing.
        """
        proj = self._godot_tree()
        (proj / "tools").mkdir()
        (proj / "tools" / "gb_eval_gen.gd").write_text("extends SceneTree\n", encoding="utf-8")
        (proj / "tools" / "gb_harness.gd").write_text("extends SceneTree\n", encoding="utf-8")
        (proj / "tools" / "gb_api_out.json").write_text("{}\n", encoding="utf-8")
        (proj / "tools" / "level_tool.gd").write_text("extends Node\nclass_name LevelTool\n",
                                                      encoding="utf-8")
        (proj / "assets").mkdir()
        (proj / "assets" / "snake.glb.import").write_text("[remap]\n", encoding="utf-8")
        res = self.gm.diff()
        for scratch in ("gb_eval_gen.gd", "gb_harness.gd", "gb_api_out.json", "snake.glb.import"):
            self.assertNotIn(scratch, res.content,
                             f"{scratch} is the box taking a reading, not a change to review")
        self.assertIn("LevelTool", res.content,
                      "a project's own script under tools/ is the author's work and must be shown")

    def test_blobs_are_named_and_never_dumped(self):
        proj = self._godot_tree()
        (proj / "assets").mkdir()
        (proj / "assets" / "snake.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 8)
        res = self.gm.diff()
        self.assertIn("snake.png", res.content, "named, so nothing is concealed from the reviewer")
        self.assertNotIn("\x89PNG", res.content)
        self.assertIn("binary", res.content.lower())

    def test_the_quality_gate_diff_parser_sees_brand_new_code(self):
        """`changed_code` was silently 0 on a new project, because there were no `+++ b/` lines."""
        import re
        self._godot_tree()
        added = [m.group(1) for line in self.gm.diff().content.splitlines()
                 for m in [re.match(r"^\+\+\+ b/(.+)$", line.strip())] if m]
        self.assertIn("GodotProject/scripts/main.gd", added)
        self.assertIn("GodotProject/scenes/main.tscn", added)

    def test_a_file_beyond_the_budget_is_named_rather_than_quietly_dropped(self):
        proj = self._godot_tree()
        for i in range(12):
            (proj / "scripts" / f"big_{i}.gd").write_text("# filler\n" * 900, encoding="utf-8")
        res = self.gm.diff(max_bytes=4000)
        self.assertIn("over budget", res.content)
        self.assertIn("fs_read", res.content, "and tell it how to see the rest")
        self.assertGreater(res.data["untracked_named_only"], 0)

    def test_staged_files_are_the_change_before_the_first_commit(self):
        """On an unborn HEAD the engineer's `git_add` is the only thing that ever made progress
        visible — and the old fallback listed only `?? ` paths, so a *staged* implementation was
        invisible twice over: `git diff` showed nothing for it, and the synthesis never asked.
        """
        proj = self._godot_tree()
        git(self.tmp, "add", "-A")
        res = self.gm.diff()
        self.assertTrue(res.ok)
        self.assertTrue(res.data["unborn_head"])
        self.assertIn("+++ b/GodotProject/scripts/snake.gd", res.content)
        self.assertIn("+class_name Snake", res.content,
                      "staged content is the change — show the bytes, not a filename")
        self.assertNotIn("(no changes)", res.content)

    def test_staged_and_untracked_are_both_shown_before_the_first_commit(self):
        """Half-staged work is still work: the staged half and the untracked half are one change."""
        proj = self._godot_tree()
        git(self.tmp, "add", "GodotProject/scripts/snake.gd")     # one file staged
        res = self.gm.diff()
        self.assertIn("+++ b/GodotProject/scripts/snake.gd", res.content, "the staged file")
        self.assertIn("+++ b/GodotProject/scripts/main.gd", res.content, "the untracked file beside it")


if __name__ == "__main__":
    unittest.main()
