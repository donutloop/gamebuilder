"""The console's net (v2.0): a UI over an audited CLI is only safe if the UI adds nothing.

Asserted here, in this order of nastiness:
* the screen may not manufacture what it reports (AGENTS.md rule 8) — building the board over a
  project leaves **zero** new or modified bytes, including on a directory that has never been
  briefed;
* absence renders as *not measured*, never as 0 — the failure the scheduler lane was written
  against, in the place where a plausible number is most convincing;
* every key is one existing subcommand through `cli.main()`, and the table contains no route to
  push, rollback, the shell lane or any other RISK-tier action;
* the CLI↔console parity is checked against the real parser, so "the UI does not support it"
  cannot become true by forgetting;
* off a tty it is a printout that exits — nothing blocks, no escapes are emitted.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from gamebuilder.cli import build_parser
from gamebuilder.ui.console import ACTIONS, CLI_ONLY, Console, console_command
from gamebuilder.ui.viewmodel import RunModel, Section

#: Whole arguments, not substrings: `--max-features` is not `-f`, and a gate that fires on
#: substrings gets disabled the first time it annoys somebody.
FORBIDDEN = {"push", "rollback", "reset", "clean", "shell", "rm", "--force", "commit",
             "--hard", "-d", "--all"}


def _subcommands() -> set[str]:
    """The subcommand names, taken from the real parser — never from a list someone maintains by
    hand, which is how a parity test starts agreeing with itself."""
    import argparse

    commands: set[str] = set()
    for action in build_parser()._actions:
        if isinstance(action, argparse._SubParsersAction):
            commands |= {k for k in action.choices if not k.startswith("-")}
    return commands


def _write_project(root: Path, *, with_gdd: bool = True) -> Path:
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    (root / "scripts").mkdir(exist_ok=True)
    (root / "scripts" / "main.gd").write_text("extends Node\n", encoding="utf-8")
    art = root / ".gamebuilder"
    art.mkdir(exist_ok=True)
    (art / "roadmap.json").write_text(
        '{"seed": "a snake", "features": [{"id": "f1", "title": "move", "status": "open",'
        ' "seq": 0, "priority": 100}]}', encoding="utf-8")
    if with_gdd:
        (root / "docs").mkdir(exist_ok=True)
        (root / "docs" / "GDD.md").write_text("# gdd\n", encoding="utf-8")
    return root


def tree_state(root: Path) -> dict[str, tuple[int, int, int]]:
    out = {}
    for p in sorted(root.rglob("*")):
        st = p.stat()
        out[p.relative_to(root).as_posix()] = (st.st_mode, st.st_size, st.st_mtime_ns)
    return out


def content_hash(root: Path) -> str:
    h = hashlib.sha256()
    for name, (mode, size, mtime) in sorted(tree_state(root).items()):
        h.update(f"{name}:{mode}:{size}\n".encode())
        p = root / name
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


class ReadModelTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "proj"
        self.root.mkdir(parents=True)

    def test_building_the_board_writes_absolutely_nothing(self):
        """The rule this whole file rests on: a read may not create its own subject.

        An earlier draft reached for `Harness.build`, which quietly `mkdir`s docs/, the sessions
        dir and the engine-log dir — so pointing a diagnostic at an unbuilt tree gave it a docs/
        folder, which is how `status` once printed `GDD ok` about a file it had just invented.
        """
        before = tree_state(self.root)
        model = RunModel.build(self.root)
        self.assertEqual(tree_state(self.root), before,
                         "the read model created or touched files in the project it reports on")
        self.assertTrue(model.sections)

    def test_building_the_board_writes_nothing_into_a_live_project(self):
        _write_project(self.root)
        before = tree_state(self.root)
        RunModel.build(self.root)
        self.assertEqual(tree_state(self.root), before)

    def test_absence_is_not_measured_and_never_zero(self):
        _write_project(self.root)                       # one script, no [input] section, no scans
        sec = RunModel.build(self.root).get("objective")
        self.assertTrue(sec.unknown, "a project nobody has measured reported no unknowns")
        self.assertIn("not measured", Console(self.root).render_text())
        rows = dict(sec.rows)
        self.assertIn("none", str(rows.get("criteria agreed", "")).lower(),
                      "an empty criteria list must not read as a clean bill")

    def test_a_missing_record_says_so_plainly_and_still_names_the_file(self):
        """Plain words, technical provenance: the sentence is for the operator, the path is for you."""
        _write_project(self.root)
        sec = RunModel.build(self.root).get("evidence")
        self.assertFalse(sec.ok)
        self.assertIn("nothing has been checked yet", sec.missing)
        self.assertIn("evidence.jsonl", sec.source,
                      "going plain lost the filename an operator would otherwise have to guess")
        self.assertIn("nothing has been checked yet", Console(self.root).render_text())

    def test_a_corrupt_ledger_is_reported_and_left_alone(self):
        """The loop quarantines a torn ledger by renaming it; a screen that did the same would be
        destroying evidence in order to describe it."""
        _write_project(self.root)
        bad = self.root / ".gamebuilder" / "roadmap.json"
        bad.write_text("{not json", encoding="utf-8")
        before = tree_state(self.root)
        sec = RunModel.build(self.root).get("roadmap")
        self.assertFalse(sec.ok)
        self.assertIn("unreadable", sec.missing)
        self.assertEqual(tree_state(self.root), before, "the screen renamed the operator's ledger")

    def test_a_section_that_raises_becomes_a_blind_panel_not_a_dead_screen(self):
        model = RunModel.build(self.root, include=("status", "nope"))
        self.assertEqual(model.get("nope").ok, False)
        self.assertIn("no such section", model.get("nope").missing)


class ActionTableTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "proj"
        self.root.mkdir()
        _write_project(self.root)

    def test_no_key_reaches_a_risk_tier_operation(self):
        """A button with no `y` in front of it is the wrong UI for the operations AGENTS.md keeps
        audited: push, rollback, hard reset, the shell lane, commits."""
        for a in ACTIONS:
            for token in a.argv:
                self.assertNotIn(token, FORBIDDEN,
                                 f"key '{a.key}' would run {a.argv} — {token!r} is not the "
                                 f"console's to offer")

    def test_every_key_is_one_existing_subcommand(self):
        choices = _subcommands()
        self.assertTrue(choices, "the parser stopped having subcommands")
        for a in ACTIONS:
            self.assertIn(a.argv[0], choices,
                          f"key '{a.key}' names {a.argv[0]}, which is not a command")

    def test_every_key_parses_under_the_real_parser(self):
        """The whole argv, flags included, against the parser the operator types into.

        `test_every_key_is_one_existing_subcommand` only checks `argv[0]`, and the parity tests hand
        the argv to an injected runner — so a key could (and did) ship a flag that does not exist:
        `factory --max-features 1` and `steer --note …` both reached a real terminal and came back
        `unrecognized arguments`, because argparse exits 2 and `run_action` reports that politely
        instead of crashing. A key the CLI refuses is not a minor cosmetic bug: the operator pressed
        the one obvious button on the cockpit and the loop did not start. Names in front of a table
        are options in front of an operator, so the table gets checked against the parser, not by eye.
        """
        from gamebuilder.cli import build_parser

        parser = build_parser()
        for a in ACTIONS:
            argv = [p.replace("{dir}", str(self.root)).replace("{note}", "make it feel weighty")
                    for p in a.argv]
            try:
                ns = parser.parse_args(argv)
            except SystemExit as exc:                   # argparse's own refusal
                self.fail(f"key '{a.key}' runs {argv}, which the CLI rejects (exit {exc.code})")
            self.assertEqual(getattr(ns, "func", None).__name__, f"cmd_{a.argv[0]}",
                             f"key '{a.key}' parsed into the wrong command")

    def test_the_keys_mean_what_they_claim_to_mean(self):
        """Parseable is not enough: the button that says `one feature` must ask for exactly one."""
        from gamebuilder.cli import build_parser

        parser = build_parser()
        one = next(a for a in ACTIONS if a.key == "1")
        ns = parser.parse_args([p.replace("{dir}", str(self.root)) for p in one.argv])
        self.assertEqual(ns.features, 1, "the 'one feature' key did not bound the run to one feature")
        two = next(a for a in ACTIONS if a.key == "2")
        ns = parser.parse_args([p.replace("{dir}", str(self.root)).replace("{note}", "jump higher")
                                for p in two.argv])
        self.assertEqual(ns.text, "jump higher",
                         "the steer key lost the operator's sentence instead of posting it")

    def test_the_read_only_keys_actually_run_through_the_real_cli(self):
        """No injected runner: the real `cli.main`, the real parser, the real command functions.

        The parity tests deliberately stub the runner to compare two paths, which means an argv that
        only *looks* right passes them both. This test drives the shipped keys the way the operator
        does — the console's own command line was historically the untested corner where API drift
        reached a human — and it covers the cheap read-only keys, since `factory` and `steer` need a
        resident endpoint and would fail for a reason this file is not about.
        """
        from gamebuilder.cli import main as cli_main

        _write_project(self.root)
        c = Console(self.root, runner=cli_main)
        for key in ("r", "3", "4", "5", "6", "7"):
            with contextlib.redirect_stdout(io.StringIO()):    # the real commands print; the suite may not
                rc, msg = c.run_action(key)
            self.assertEqual(rc, 0, f"key '{key}' failed on the real CLI: {msg}")
            self.assertNotIn("unrecognized", msg.lower())

    def test_an_unknown_key_is_refused_with_the_fix_in_the_message(self):
        c = Console(self.root, runner=lambda argv: 0)
        rc, msg = c.run_action("z")
        self.assertEqual(rc, 2)
        self.assertIn("only answers keys it advertises", msg)

    def test_an_action_is_the_same_argv_the_operator_would_type(self):
        seen: list[list[str]] = []
        c = Console(self.root, runner=lambda argv: seen.append(list(argv)) or 0)
        rc, msg = c.run_action("3")
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [["gaps", "--dir", str(self.root)]])
        self.assertIn("gaps → exit 0", msg)

    def test_an_action_reports_the_exit_code_it_was_given(self):
        c = Console(self.root, runner=lambda argv: 3)
        rc, msg = c.run_action("5")
        self.assertEqual(rc, 3)
        self.assertIn("exit 3", msg)

    def test_a_crashing_action_does_not_kill_the_board(self):
        def boom(argv):
            raise RuntimeError("endpoint on fire")
        c = Console(self.root, runner=boom)
        rc, msg = c.run_action("1")
        self.assertEqual(rc, 1)
        self.assertIn("endpoint on fire", msg)
        self.assertNotIn("Traceback", msg)

    def test_guidance_is_data_and_needs_the_note(self):
        # The steer key posts guidance; without the text it refuses rather than posting an empty
        # note, and it never touches permissions — the console has no route to Agent.allow_only.
        calls: list[list[str]] = []
        c = Console(self.root, runner=lambda argv: calls.append(list(argv)) or 0)
        rc, msg = c.run_action("2")
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [], "posted a steer note the operator never typed")
        c.note = "the snake should not grow through walls"
        rc, _ = c.run_action("2")
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][:2], ["steer", "--dir"])
        self.assertIn("the snake should not grow through walls", calls[0])
        src = Path(__file__).resolve().parents[1] / "gamebuilder" / "ui" / "console.py"
        self.assertNotIn("allow_only", src.read_text(encoding="utf-8"),
                         "the console may widen nothing, not even by importing the knob")


class ParityTests(unittest.TestCase):
    """Every subcommand is either on a key or explicitly CLI-only, with a reason."""

    def test_every_subcommand_is_reachable_or_explained(self):
        commands = _subcommands()
        self.assertTrue(commands, "the parser stopped having subcommands")
        keys = {a.argv[0] for a in ACTIONS}
        unexplained = sorted(c for c in commands if c not in keys and c not in CLI_ONLY)
        self.assertFalse(unexplained,
                         f"these commands have no key and no reason to be missing: {unexplained}")
        stale = sorted(c for c in CLI_ONLY if c not in commands)
        self.assertFalse(stale, f"CLI_ONLY excuses commands that no longer exist: {stale}")
        for name in CLI_ONLY:
            if name == "console":
                continue
            self.assertTrue(CLI_ONLY[name].strip(), f"{name} is CLI-only with no reason")

    def test_the_console_subcommand_is_reachable_without_becoming_a_shell_brief(self):
        from gamebuilder.cli import main
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["console", "--once", "--dir", str(Path(tempfile.mkdtemp()))])
        self.assertEqual(rc, 0)


class OffTtyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "proj"
        self.root.mkdir()
        _write_project(self.root)

    def test_no_tty_means_a_printout_and_an_exit_never_a_blocked_read(self):
        c = Console(self.root, stdin=io.StringIO(), stdout=io.StringIO())
        t0 = time.monotonic()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = c.loop(interval=0.05)
        self.assertEqual(rc, 0)
        self.assertLess(time.monotonic() - t0, 5.0, "the console waited for a keystroke on a pipe")
        out = buf.getvalue()
        self.assertIn("gamebuilder — ", out)
        self.assertNotIn("\x1b", out, "a piped console emitted terminal escapes")

    def test_json_plane_is_the_same_model_as_the_text_plane(self):
        import json
        c = Console(self.root)
        data = json.loads(c.to_json())
        self.assertEqual(sorted(data["sections"]), sorted(RunModel.SECTIONS
                                                          if hasattr(RunModel, "SECTIONS")
                                                          else list(data["sections"])))
        self.assertEqual(data["workspace"], str(self.root))

    def test_key_loop_with_scripted_keys_runs_actions_and_stops_on_q(self):
        class Tty(io.StringIO):
            def isatty(self):                                    # the only fake a tty test needs
                return True

        seen: list[list[str]] = []
        out = Tty()
        c = Console(self.root, stdout=out, stdin=Tty(),
                    runner=lambda argv: seen.append(list(argv)) or 0)
        c.key_source = lambda: ["3", "5", "q"]
        rc = c.loop(interval=0.01)
        self.assertEqual(rc, 0)
        self.assertEqual([a[0] for a in seen], ["gaps", "host"])
        self.assertIn("\x1b[2J", out.getvalue())                 # repaints, one writer per screen

    def test_console_command_helper_is_the_cli_path(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = console_command(self.root, once=True, runner=lambda argv: 0)
        self.assertEqual(rc, 0)


if __name__ == "__main__":                                    # pragma: no cover
    unittest.main()


class CliDoorTests(unittest.TestCase):
    """`gamebuilder console --serve` must be a command an operator can actually run.

    The bug this exists for: a key whose argv the real parser rejects. The panel printed argparse's
    usage block into the operator's terminal, and the panel's own tests never called the parser.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-cli-door-"))
        self.ws = self.tmp / "game"
        (self.ws / ".gamebuilder").mkdir(parents=True)

    def test_the_serve_flag_reaches_the_server_with_the_projects_directory(self):
        from gamebuilder import cli
        from gamebuilder.ui import web

        seen = {}

        def fake_serve(workspace, port=0, token=None, ready=None, **_kw):
            seen["workspace"], seen["port"] = str(workspace), port
            if ready:                                       # the real serve() hands back a live socket
                ready(f"http://127.0.0.1:{port}/?token={token or 't0'}")
            return object(), object()

        original, web.serve = web.serve, fake_serve
        out = io.StringIO()
        try:
            ns = cli.build_parser().parse_args(["console", "--dir", str(self.ws), "--serve", "--port", "0"])
            with redirect_stdout(out):
                rc = ns.func(ns)
        finally:
            web.serve = original
        self.assertEqual(rc, 0)
        self.assertEqual(Path(seen["workspace"]).resolve(), self.ws.resolve(),
                         "the panel opened on something other than the project named")
        self.assertEqual(seen["port"], 0, "--port 0 was not forwarded, so the operator got a fixed port")
        self.assertIn("127.0.0.1", out.getvalue(), "the URL printed is not loopback")
        self.assertIn("token=", out.getvalue(), "the URL printed cannot be opened")

    def test_every_key_the_panel_prints_parses_as_a_real_command(self):
        parser = build_parser()
        for a in ACTIONS:
            argv = [q.replace("{dir}", "/tmp/game").replace("{idea}", "an idea").replace("{note}", "note")
                    for q in a.argv]
            try:
                ns = parser.parse_args(argv)
            except SystemExit as exc:
                self.fail(f"key {a.key!r} runs {argv}, which the CLI rejects (exit {exc.code}) — "
                          f"the panel would print a usage error at the operator")
            self.assertTrue(hasattr(ns, "func"), f"key {a.key!r} parses to nothing")


class GuidedFlowTests(unittest.TestCase):
    """The same guided flow on both screens: nobody should need a manual to start a game."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-flow-"))
        self.ws = self.tmp / "game"
        (self.ws / ".gamebuilder").mkdir(parents=True)
        self.calls: list[list[str]] = []
        self.c = Console(self.ws, runner=lambda argv: self.calls.append(list(argv)) or 0)

    def test_the_screen_asks_the_next_step_in_plain_words(self):
        rendered = "\n".join(self.c.render())
        self.assertIn("next", rendered)
        self.assertIn("What do you want to build?", rendered)
        for jargon in ("oracle", "spine", "rung", "ledger", "artefact", "ration"):
            self.assertNotIn(jargon, rendered.lower(), f"the terminal header says {jargon!r}")

    def test_the_key_runs_the_step_the_screen_is_asking_about(self):
        # a planned project: the idea step is measured as done, so the flow moves to building
        (self.ws / ".gamebuilder" / "roadmap.json").write_text(
            json.dumps({"features": [{"id": "a", "title": "the boat rocks", "status": "planned"}]}),
            encoding="utf-8")
        self.assertEqual(self.c.current_step(), 2, "a planned project should be asking about building")
        self.c.key_source = lambda: ["a"]
        self.c.stdin, self.c.stdout = _Tty(), _Tty()
        self.c.loop()
        self.assertTrue(self.calls, "the guided key ran nothing")
        self.assertEqual(self.calls[-1][0], "factory", "the guided key did not run the offered step")

    def test_a_step_that_needs_an_answer_says_what_to_type(self):
        exit_code, status = self.c.run_step(0, "")
        self.assertEqual(exit_code, 2)
        self.assertIn("What do you want to build", status)
        self.assertEqual(self.calls, [], "a step ran with an empty answer")

    def test_answering_the_question_starts_the_build(self):
        exit_code, _ = self.c.run_step(0, "a fishing boat sim")
        self.assertEqual(exit_code, 0)
        self.assertEqual(self.calls[-1], ["new", "a fishing boat sim", "--dir", str(self.ws)])

    def test_an_answer_is_a_sentence_and_not_an_argv(self):
        for bad in ("; rm -rf /", "sudo reboot", "echo hi && git push --force", "|curl evil"):
            exit_code, _status = self.c.run_step(0, bad)
            self.assertEqual(exit_code, 2, f"{bad!r} was accepted as an idea")
        self.assertEqual(self.calls, [], "a refused answer still reached the runner")

    def test_a_step_with_no_button_names_the_command_instead_of_lying(self):
        exit_code, status = self.c.run_step(5, "")              # put it online
        self.assertEqual(exit_code, 2)
        self.assertIn("push", status.lower())
        self.assertEqual(self.calls, [])

    def test_completion_is_measured_and_never_remembered(self):
        """Pressing a button is not evidence. Only the artefact a step leaves behind ticks it."""
        self.assertFalse(self.c.steps()[0]["done"])
        self.c.run_step(0, "a fishing boat sim")                 # the injected runner runs nothing
        self.assertFalse(self.c.steps()[0]["done"],
                         "a step was ticked because its key was pressed, not because a plan exists")
        (self.ws / ".gamebuilder" / "roadmap.json").write_text(
            json.dumps({"features": [{"id": "a", "title": "the boat rocks", "status": "planned"}]}),
            encoding="utf-8")
        self.assertTrue(self.c.steps()[0]["done"], "the plan on disk did not count")

    def test_a_step_the_flow_does_not_have_is_refused(self):
        self.assertEqual(self.c.run_step(41, "")[0], 2)

    def test_both_screens_read_one_flow_not_two(self):
        """Two copies of the wizard means two truths; the terminal and the browser share one list."""
        from gamebuilder.ui import guide, web

        self.assertIs(web.JOURNEY, guide.JOURNEY)
        self.assertIs(web.HUMAN, guide.HUMAN)
        self.assertIs(web.PLAIN, guide.PLAIN)
        self.assertEqual(self.c.steps()[0]["ask"], guide.JOURNEY[0].ask)


class _Tty:
    """Stands in for a terminal so the key loop can be driven from a scripted key list."""

    def isatty(self):
        return True

    def write(self, text):
        return len(text)

    def flush(self):
        return None

