"""The command surface: exactly one command, and no way to reach the ones that were removed.

AGENTS.md has a standing rule that the CLI whitelist is checked *against the real parser, not by
eye*. This file is that rule, rewritten for the one-command surface, plus the failure each old
command used to be able to cause:

* a second `add_parser` that reaches `main()` — parity dies and the README lies;
* an unknown first word being treated as a game description — a typo becomes a multi-hour GPU build;
* a bare `gamebuilder` inventing the project it would then report on (AGENTS.md rule 8 — `status`
  once seeded a GDD into any directory it was pointed at);
* a flag in the help text that argparse has never heard of: `gamebuilder … --max-features` shipped
  once, and exit 2 in an operator's terminal is how it was found.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gamebuilder import cli                                              # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

#: Everything the harness used to expose. None of it may be reachable now; each one is a control
#: plane that was removed for a reason, and a silent re-export is how one comes back.
REMOVED = ("shell", "run", "doctor", "init", "status", "tools", "art", "assets", "sessions",
           "steer", "godot", "vision", "evidence", "acceptance", "snapshot", "autopilot", "factory",
           "roadmap", "gaps", "objective", "host", "console", "new")


class SurfaceTests(unittest.TestCase):
    def setUp(self):
        self.parser = cli.build_parser()

    def _subcommands(self) -> list[str]:
        for action in self.parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                return list(action.choices)
        return []

    def test_the_parser_exposes_exactly_one_command(self):
        self.assertEqual(self._subcommands(), [cli.COMMAND],
                         "the two-command surface is a hard requirement; a second add_parser is a "
                         "new control plane")

    def test_main_refuses_every_removed_command_instead_of_guessing(self):
        for word in REMOVED:
            with self.subTest(command=word):
                err = io.StringIO()
                old, sys.stderr = sys.stderr, err
                try:
                    code = cli.main([word])
                finally:
                    sys.stderr = old
                self.assertEqual(code, 2, f"`gamebuilder {word}` should be gone, not repurposed")
                self.assertIn(word, err.getvalue(), "the refusal should name what it refused")

    def test_an_unknown_first_word_never_becomes_a_game_description(self):
        """`gamebuilder "a platformer about toast"` must not start a build: a typo is not a brief."""
        self.assertEqual(cli.main(["a platformer about toast"]), 2)

    def test_the_only_command_is_the_one_the_docs_name(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"gamebuilder {cli.COMMAND}", readme,
                      "the README must name the command that exists")

    def test_no_shipped_flag_is_unknown_to_the_parser(self):
        """Every flag the help text advertises must exist in the parser.

        `--max-features` once shipped in a help screen and reached an operator's terminal as exit 2.
        The test is the real `build_parser()`, so a flag that is only prose cannot pass it.
        """
        out = io.StringIO()
        old, sys.stdout = sys.stdout, out
        try:
            cli.main([cli.COMMAND, "--help"])
        except SystemExit:
            pass
        finally:
            sys.stdout = old
        advertised = {w.strip(",=").split("=")[0] for w in out.getvalue().split()
                      if w.startswith("--") and len(w) > 2}
        known: set[str] = set()
        for action in self.parser._actions:
            known |= set(action.option_strings)
        for action in self.parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for sub in action.choices.values():
                    for a in sub._actions:
                        known |= set(a.option_strings)
        unknown = sorted(advertised - known)
        self.assertEqual(unknown, [], "the help text advertises flags argparse has never heard of")

    def test_a_realistic_command_line_parses(self):
        """The invocation from the README, parsed by the parser that ships."""
        args = self.parser.parse_args(
            [cli.COMMAND, "a neon snake with mesh enemies", "--dir", "/tmp/x", "--features", "3",
             "--minutes", "20", "--bar", "slice", "--no-shots", "--log-level", "debug", "--new"])
        self.assertEqual(" ".join(args.description), "a neon snake with mesh enemies")
        self.assertEqual((args.features, args.minutes, args.bar, args.no_shots, args.log_level,
                          args.new), (3, 20.0, "slice", True, "debug", True))

    def test_giving_up_is_something_the_operator_has_to_ask_for(self):
        """The default is 0 — the loop never stops itself — and the knob exists for a human who wants
        the old behaviour. Asserted on the real parser because the policy is only as good as the
        command line that reaches it: a flag nobody can pass is a default nobody can change."""
        default = self.parser.parse_args([cli.COMMAND, "x"])
        self.assertEqual(default.stop_after_failures, 0,
                         "a nonzero default would resurrect the give-up rule that lost 88 minutes")
        armed = self.parser.parse_args([cli.COMMAND, "x", "--stop-after-failures", "4"])
        self.assertEqual(armed.stop_after_failures, 4)

    def test_help_and_version_still_work(self):
        self.assertEqual(cli.main(["--version"]), 0)
        self.assertEqual(cli.main(["--help"]), 0)


class DoorDoesNotWriteTests(unittest.TestCase):
    """`gamebuilder` with no arguments is a read. It may not create the thing it reports on."""

    def _run(self, cwd: Path, *argv: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.update({"PYTHONPATH": str(ROOT), "NO_COLOR": "1", "HOME": str(cwd)})
        return subprocess.run([sys.executable, "-m", "gamebuilder", *argv], capture_output=True,
                              text=True, timeout=90, env=env, cwd=str(cwd))

    def _tree(self, cwd: Path) -> list[str]:
        return sorted(str(p.relative_to(cwd)) for p in cwd.rglob("*"))

    def test_bare_invocation_creates_nothing(self):
        cwd = Path(tempfile.mkdtemp(prefix="gb-door-"))
        before = self._tree(cwd)
        r = self._run(cwd)
        self.assertEqual(self._tree(cwd), before,
                         "the door wrote into the project it was only supposed to describe")
        self.assertEqual(r.returncode, 2)
        self.assertIn("nothing is being built", r.stdout)
        self.assertNotIn("Traceback", r.stdout + r.stderr)

    def test_bare_invocation_names_the_session_that_owns_the_directory(self):
        cwd = Path(tempfile.mkdtemp(prefix="gb-door2-"))
        from gamebuilder.core.runs import RunStore

        store = RunStore(cwd)
        store.begin("a newsroom sim", model="m")
        r = self._run(cwd)
        self.assertIn("a newsroom sim", r.stdout)
        self.assertIn("running", r.stdout)
        self.assertIn("type in its terminal", r.stdout.lower(),
                      "it must send you to the live process, not start a competing one")

    def test_a_stale_claim_says_the_process_is_gone_and_offers_the_resume(self):
        cwd = Path(tempfile.mkdtemp(prefix="gb-door3-"))
        from gamebuilder.core.runs import RunStore

        store = RunStore(cwd)
        rec = store.begin("a newsroom sim", model="m")
        rec.pid = 999_999
        store._save(rec)
        r = self._run(cwd)
        self.assertIn("--resume", r.stdout)
        self.assertNotIn("◆ feature", r.stdout, "reading the state must not start building")


class SourceHygieneTests(unittest.TestCase):
    """The removed lanes must not be reachable from the two modules that are left standing."""

    def test_cli_module_has_no_subcommand_beyond_the_one(self):
        src = (ROOT / "gamebuilder" / "cli.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        added = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "add_parser"]
        self.assertEqual(len(added), 1,
                         f"one add_parser is the contract, found {len(added)}")

    def test_no_product_module_imports_the_deleted_ui_package(self):
        for p in (ROOT / "gamebuilder").rglob("*.py"):
            src = p.read_text(encoding="utf-8")
            tree = ast.parse(src)
            for n in ast.walk(tree):
                mod = getattr(n, "module", None) or ""
                if isinstance(n, (ast.ImportFrom,)) and (mod == "gamebuilder.ui" or
                                                         mod.endswith(".ui") or mod.startswith("gamebuilder.ui.")):
                    self.fail(f"{p.name} still imports the deleted cockpit package: {mod}")
                self.assertNotIn("ui.repl", src)
                self.assertNotIn("ui.web", src)


if __name__ == "__main__":                                              # pragma: no cover
    unittest.main(verbosity=2)
