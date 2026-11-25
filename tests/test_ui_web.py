"""The cockpit's contract: it may show, it may call the CLI, and it may not do anything else.

These tests are the reason the panel is allowed to exist next to a harness that can spend a GPU-day.
Each one attacks the failure the panel would introduce if it were an ordinary web front end:

* a panel that **writes** what it reports on (the `status`/GDD mistake, again, but on a screen);
* a panel that takes a **command** from the browser (a shell with nicer CSS);
* a panel that reaches **outside** the project (an artefact drawer that reads ~/.ssh);
* a panel that **looks green** because nobody measured anything (0→100 with 0 measured rungs);
* a panel that is **reachable by someone else** (a bind off loopback, or no token);
* a panel that runs **two engine passes at once** because the operator opened two tabs.

The injected `runner`/`seat` are the same seams the terminal console uses, so the web layer is
exercised over the real `ACTIONS` table rather than a fixture vocabulary of its own.
"""

from __future__ import annotations

import json
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from gamebuilder import cli
from gamebuilder.ui import web
from gamebuilder.ui.console import ACTIONS


# --------------------------------------------------------------------------- fixtures

def _project(root: Path, *, built: bool = False) -> Path:
    """A project directory, either untouched or with the artefacts a real run leaves behind."""
    ws = root / "game"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "docs").mkdir(exist_ok=True)
    (ws / "docs" / "GDD.md").write_text("# Hollow Signal\n\nA signal hunt on a dead relay station.\n",
                                        encoding="utf-8")
    art = ws / ".gamebuilder"
    art.mkdir(exist_ok=True)
    if not built:
        return ws
    (art / "frames").mkdir(exist_ok=True)
    (art / "frames" / "last.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 600)
    (art / "logs").mkdir(exist_ok=True)
    (art / "logs" / "godot-validate.log").write_text("Godot v4.7.2\nok\n", encoding="utf-8")
    (art / "run_metrics.jsonl").write_text(
        json.dumps({"ev": "role", "role": "engineer", "tokens": 1200, "reads": 6, "turns": 4}) + "\n"
        + json.dumps({"ev": "role", "role": "qa", "tokens": 400, "reads": 2, "turns": 2}) + "\n"
        + json.dumps({"ev": "feature", "title": "player lands with weight", "status": "done",
                      "turns": 6, "tool_calls": 9, "wall_s": 41.5, "sha": "deadbeefcafe",
                      "score": 7, "possible": 8, "skipped": {"reviewer": "qa captured a green pass"}})
        + "\n", encoding="utf-8")
    return ws


def _cockpit(ws: Path, *, runner=None, seat=None) -> web.Cockpit:
    calls: list[list[str]] = []

    def default_runner(argv: list[str]) -> int:
        calls.append(list(argv))
        return 0

    c = web.Cockpit(ws, runner=runner or default_runner,
                    seat=seat or (lambda: {"holder": "", "held_s": 0.0, "completions_inflight": 0}))
    c.calls = calls                                            # type: ignore[attr-defined]
    return c


class _Served(unittest.TestCase):
    """Brings up a real server on a real loopback port and talks to it over HTTP."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = _project(Path(self._tmp.name), built=True)
        self.calls: list[list[str]] = []

        def runner(argv: list[str]) -> int:
            self.calls.append(list(argv))
            print(f"ran {' '.join(argv)}")
            return 0

        self.runner: object = runner
        self.httpd, self.cockpit = web.serve(self.ws, port=0, once=True, runner=runner,
                                            seat=lambda: {"holder": "", "held_s": 0.0,
                                                          "completions_inflight": 0})
        self.addCleanup(self.httpd.server_close)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.tok = self.cockpit.token
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05},
                         daemon=True).start()
        self.addCleanup(self.httpd.shutdown)

    # ---------------------------------------------------------------- transport
    def get(self, path: str, *, token: str | None = "same"):
        url = f"{self.base}{path}"
        if token == "same":
            url += ("&" if "?" in url else "?") + f"token={self.tok}"
        req = urllib.request.Request(url)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            blob = exc.read()
            exc.close()                                        # an unclosed error fp is a leaked socket
            return exc.code, blob

    def get_json(self, path: str, **kw):
        status, blob = self.get(path, **kw)
        return status, json.loads(blob.decode("utf-8"))

    def post(self, path: str, body: dict, *, token: str | None = "same"):
        url = f"{self.base}{path}"
        if token == "same":
            url += ("&" if "?" in url else "?") + f"token={self.tok}"
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              "X-GB-Token": self.tok if token == "same" else str(token)})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            exc.close()
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw}


# --------------------------------------------------------------------------- the door

class AccessTests(_Served):
    def test_no_token_is_a_refusal_that_names_the_way_in(self):
        status, blob = self.get("/api/state", token=None)
        self.assertEqual(status, 403)
        self.assertIn("token", json.loads(blob.decode())["refused"].lower())

    def test_a_wrong_token_does_not_leak_whether_the_path_exists(self):
        for path in ("/api/state", "/api/artefact?path=docs/GDD.md"):
            status, blob = self.get(path, token="not-the-token")
            self.assertEqual(status, 403, f"{path} answered without the token")
            self.assertNotIn("GDD", blob.decode(), "a refusal quoted project contents back")

    def test_the_page_itself_needs_the_token_too(self):
        """The index prints the absolute workspace path, so an untokened GET is a directory listing."""
        status, _ = self.get("/", token=None)
        self.assertEqual(status, 403)

    def test_a_non_loopback_bind_is_refused_by_name(self):
        """There is no --host flag and this is why: a control panel for a GPU box is not a web service."""
        with self.assertRaises(web.Refused) as cm:
            web.serve(self.ws, host="0.0.0.0", port=0, once=True)
        self.assertIn("loopback", str(cm.exception).lower())
        self.assertEqual(cm.exception.status, 400)


# --------------------------------------------------------------------------- the read

class ReadDoesNotWriteTests(_Served):
    def tree(self) -> dict[str, tuple[int, int, int]]:
        return {p.relative_to(self.ws).as_posix(): (st.st_mode, st.st_size, st.st_mtime_ns)
                for p in sorted(self.ws.rglob("*"))
                if (st := p.stat()) or True}

    def test_polling_the_panel_changes_not_one_byte(self):
        before = self.tree()
        for _ in range(3):
            status, _state = self.get_json("/api/state")
            self.assertEqual(status, 200)
        self.assertEqual(self.tree(), before, "a poll created or touched a file in the project")

    def test_the_panel_renders_with_the_endpoint_unreachable_and_no_seat_taken(self):
        """A screen that needed a completion or the GPU to draw itself would be a second caller."""
        from gamebuilder.safety.gpu import GATE

        self.get_json("/api/state")
        self.assertEqual(GATE.holder(), "", "drawing the panel took the device seat")

    def test_reading_an_index_the_project_never_had_reports_absence(self):
        """The 0→100 lie: an unmeasured game must not read as a 0-score game, and must not be 100."""
        bare = _project(Path(self._tmp.name) / "fresh")
        state = _cockpit(bare).state()
        rungs = state["ascent"]["rungs"]
        self.assertTrue(rungs, "the ladder vanished instead of reporting nothing-measured")
        self.assertEqual(state["ascent"]["measured"], 0)
        self.assertEqual(state["ascent"]["score"], 0.0)
        self.assertTrue(all(r["state"] == "unknown" for r in rungs),
                        "an unmeasured rung reported itself held or missed")
        ob = state["sections"]["objective"]
        self.assertTrue(ob["unknown"], "the index claimed to have measured everything")
        self.assertIn("unmeasured", ob["rows"]["index"].lower())
        # the shape of the lie: a metric nobody probed printing `0`, which reads as "none found"
        for name in ob["unknown"]:
            self.assertNotEqual(str(ob["rows"].get(name, "")).strip(), "0",
                                f"{name} was never probed but the panel prints 0")
        self.assertIn("none", ob["rows"]["criteria agreed"].lower())
        self.assertFalse(state["momentum"]["available"])
        self.assertTrue(state["momentum"]["why"], "absence with no reason is wallpaper")


class ShowcaseHonestyTests(_Served):
    def test_a_frame_is_only_seen_once_vision_has_reviewed_those_bytes(self):
        """A PNG on disk is not proof anyone looked; the strip must not clap for a file existing."""
        status, state = self.get_json("/api/state")
        self.assertEqual(status, 200)
        frames = state["showcase"]["frames"]
        self.assertEqual(len(frames), 1)
        self.assertFalse(frames[0]["looked"], "an unreviewed frame was shown as looked at")
        self.assertEqual(state["showcase"]["unreviewed"], 1)

    def test_a_current_review_flips_the_frame_to_look_at(self):
        """`looked` follows the review for those exact bytes — sha and mtime, the product's own rule."""
        import hashlib

        from gamebuilder.core.vision import review_path

        frame = self.ws / ".gamebuilder" / "frames" / "last.png"
        review_path(frame).write_text(json.dumps({
            "verdict": "reads well", "severity": "minor",
            "frame_sha256": hashlib.sha256(frame.read_bytes()).hexdigest(),
            "frame_mtime": frame.stat().st_mtime}), encoding="utf-8")
        self.assertTrue(_cockpit(self.ws).state()["showcase"]["frames"][0]["looked"],
                        "a reviewed frame still claimed nobody had looked")

    def test_a_review_of_different_bytes_does_not_count(self):
        """The other half of the rule: a stale review must not green a re-captured frame."""
        from gamebuilder.core.vision import review_path

        frame = self.ws / ".gamebuilder" / "frames" / "last.png"
        review_path(frame).write_text(json.dumps({"verdict": "reads well", "severity": "minor",
                                                  "frame_sha256": "0" * 64,
                                                  "frame_mtime": frame.stat().st_mtime}),
                                      encoding="utf-8")
        self.assertFalse(_cockpit(self.ws).state()["showcase"]["frames"][0]["looked"],
                         "a review of other bytes was shown as having seen this frame")

    def test_the_bill_attributes_role_tokens_to_the_feature_that_spent_them(self):
        """Feature rows carry no token field; a panel that read `feature.tokens` would print 0."""
        _st, state = self.get_json("/api/state")
        feats = state["bill"]["features"]
        self.assertEqual(len(feats), 1)
        self.assertEqual(feats[0]["tokens"], 1600, "the feature billed itself nothing")
        self.assertEqual(feats[0]["reads"], 8)
        self.assertEqual(state["momentum"]["shipped"], 1)
        self.assertEqual(state["momentum"]["tokens_recent"], 1600)


# --------------------------------------------------------------------------- the one door

class ActionTests(_Served):
    def test_a_key_runs_the_same_argv_the_terminal_console_runs(self):
        """One table, two front ends: parity is by construction, and this is the proof."""
        action = next(a for a in ACTIONS if a.key == "3")
        status, res = self.post("/api/action", {"key": "3"})
        self.assertEqual(status, 200)
        self.assertEqual(res["exit"], 0)
        expected = [a.replace("{dir}", str(self.ws)) for a in action.argv]
        self.assertEqual(self.calls[-1], expected,
                         "the web key ran a different command than the terminal key")

    def test_the_body_may_carry_a_key_and_a_note_and_nothing_else(self):
        """No route takes a command line. A browser-supplied argv would be a shell with a theme.

        Asserted by *equality with the table*, not by scanning for scary substrings: the workspace
        path is a random temp directory, and a substring check over it is a test that fails at
        random (one run tripped on a tempdir whose name happened to contain "rm").
        """
        action = next(a for a in ACTIONS if a.key == "6")
        status, res = self.post("/api/action", {"key": "6", "argv": ["rm", "-rf", "/"],
                                                "command": "git push --force"})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.calls), 1, "the panel ran more than the one command the table names")
        self.assertEqual(self.calls[0], [p.replace("{dir}", str(self.ws)) for p in action.argv],
                         "what ran was not the table's argv — the request shaped the command")

    def test_an_unknown_key_is_refused_naming_the_keys_that_exist(self):
        status, res = self.post("/api/action", {"key": "p"})
        self.assertEqual(status, 400)
        self.assertIn("p", res["refused"])
        self.assertIn("r", res["refused"], "the refusal did not show the operator what it does answer")

    def test_there_is_no_key_for_the_risk_tier(self):
        """Push, rollback, reset, clean and the shell lane are absent from the only vocabulary."""
        verbs = " ".join(" ".join(a.argv) for a in ACTIONS).lower()
        for forbidden in ("push", "rollback", "reset", "clean", "shell", "exec", "rm "):
            self.assertNotIn(forbidden, verbs, f"the action table offers {forbidden!r}")

    def test_two_tabs_may_not_run_two_actions_at_once(self):
        """One session at a time is a product invariant; a second front end may not launder it away."""
        gate = threading.Event()

        def slow(argv: list[str]) -> int:
            gate.wait(5)
            return 0

        self.cockpit.console.runner = slow
        result: dict[str, tuple[int, dict]] = {}
        first = threading.Thread(target=lambda: result.update(
            one=self.post("/api/action", {"key": "1"})))
        first.start()
        while not self.cockpit._busy:                          # noqa: SLF001 - waiting for the claim
            threading.Event().wait(0.02)
        status, res = self.post("/api/action", {"key": "3"})
        gate.set()
        first.join(6)
        self.assertEqual(status, 409, "two actions ran side by side")
        self.assertIn("one action at a time", res["refused"])

    def test_a_broken_inbox_key_still_reports_instead_of_dropping_the_connection(self):
        status, res = self.post("/api/action", {"key": "2", "note": "make the flashlight flicker"})
        self.assertEqual(status, 200)
        self.assertIn("exit", res)


class ArtefactTests(_Served):
    def test_an_artefact_the_panel_named_is_readable(self):
        status, res = self.get_json("/api/artefact?path=.gamebuilder/logs/godot-validate.log")
        self.assertEqual(status, 200)
        self.assertIn("Godot", res["text"])

    def test_traversal_is_refused(self):
        for rel in ("../../etc/passwd", ".gamebuilder/../../../etc/passwd", "/etc/passwd",
                    "~/ssh/id_ed25519"):
            status, res = self.get_json(f"/api/artefact?path={urllib.parse.quote(rel)}")
            self.assertGreaterEqual(status, 400, f"{rel} was served")
            self.assertNotIn("root:", json.dumps(res), f"{rel} came back with file contents")

    def test_a_symlink_out_of_the_tree_is_refused_wherever_it_points(self):
        """The nastier variant: a link *inside* the project that resolves outside it."""
        link = self.ws / ".gamebuilder" / "logs" / "leak.log"
        try:
            link.symlink_to("/etc/passwd")
        except OSError:                                       # filesystem without symlinks
            self.skipTest("symlinks unavailable here")
        self.addCleanup(link.unlink, missing_ok=True)
        status, res = self.get_json("/api/artefact?path=.gamebuilder/logs/leak.log")
        self.assertEqual(status, 403)
        self.assertIn("project", res["refused"])

    def test_a_missing_artefact_says_so_instead_of_serving_nothing(self):
        status, res = self.get_json("/api/artefact?path=.gamebuilder/logs/nope.log")
        self.assertEqual(status, 404)
        self.assertIn("not on disk", res["refused"])

    def test_the_image_route_is_limited_to_captured_frames(self):
        """Otherwise `<img src>` is an arbitrary file read that survives the token check in a URL."""
        status, _ = self.get("/api/artefact/img?path=.gamebuilder/frames/last.png")
        self.assertEqual(status, 200)
        status, _ = self.get("/api/artefact/img?path=docs/GDD.md")
        self.assertEqual(status, 403)
        status, _ = self.get("/api/artefact/img?path=../../etc/passwd")
        self.assertEqual(status, 403)


class PageTests(_Served):
    def test_the_document_carries_everything_it_needs(self):
        """No CDN, no font download: a Spark behind SSH with no internet must still get the panel."""
        status, blob = self.get("/")
        html = blob.decode("utf-8")
        self.assertEqual(status, 200)
        for needle in ("<script src", "<link rel=\"stylesheet\"", "cdn.", "googleapis", "unpkg",
                       "jsdelivr"):
            self.assertNotIn(needle, html, f"the page reaches out for {needle!r}")
        remote = html.replace("http://127.0.0.1", "").replace("http://www.w3.org/2000/svg", "")
        for scheme in ("http://", "https://"):
            self.assertNotIn(scheme, remote,
                             f"the page reaches out over {scheme} — it must work with no network")

    def test_the_page_has_no_command_vocabulary_of_its_own(self):
        """The keys come from /api/state's action list, so the JS cannot drift from the CLI."""
        _st, html = self.get("/")
        text = html.decode("utf-8")
        for argv_word in ("factory ", "godot_cli", "git_", "--push", "autopilot "):
            self.assertNotIn(argv_word, text, f"the page hard-codes {argv_word!r}")

    def test_the_state_offers_the_same_keys_the_console_answers(self):
        _st, state = self.get_json("/api/state")
        self.assertEqual([a["key"] for a in state["actions"]],
                         [a.key for a in ACTIONS if a.key != "r"])
        self.assertTrue(all(a["argv"][0] for a in state["actions"]))

    def test_the_served_argv_parses_under_the_real_parser(self):
        """The panel prints commands the operator can press, so every flag it contains has to exist.

        This is the failure the operator found first: the ▶ button on the hero posted key `1`, which
        carried `factory --max-features 1`, and argparse answered in the terminal with
        `unrecognized arguments` while the panel sat there looking idle. The action table is the one
        vocabulary shared by both screens, and it is checked here against the real parser rather than
        read by eye.
        """
        from gamebuilder.cli import build_parser

        parser = build_parser()
        _st, state = self.get_json("/api/state")
        self.assertTrue(state["actions"], "the panel served no keys at all")
        for a in state["actions"]:
            argv = [p.replace("{dir}", str(self.ws)).replace("{note}", "n") for p in a["argv"]]
            try:
                ns = parser.parse_args(argv)
            except SystemExit as exc:
                self.fail(f"the served key {a['key']!r} runs {argv}, which the CLI rejects "
                          f"(exit {exc.code})")
            self.assertEqual(getattr(ns, "func", None).__name__, f"cmd_{argv[0]}")

    def test_the_panel_shows_the_next_move_and_the_key_that_performs_it(self):
        _st, state = self.get_json("/api/state")
        self.assertIn("label", state["next"])
        self.assertIn("key", state["next"])

    def test_risk_tier_verbs_never_appear_in_the_served_page(self):
        _st, blob = self.get("/")
        html = blob.decode("utf-8").lower()
        for forbidden in ("rollback", "git push", "reset --hard", "clean -fd"):
            self.assertNotIn(forbidden, html)


class CliDoorTests(unittest.TestCase):
    """`gamebuilder console --serve`'s argument handling.

    `serve()` runs until interrupted, so these stub it: a test that started the real server would
    hang the suite, and a suite that has to be killed is a suite nobody runs.
    """

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = _project(Path(self._tmp.name), built=True)
        self._real_serve = web.serve
        self.addCleanup(setattr, web, "serve", self._real_serve)
        self.printed: list[str] = []
        import builtins
        real = builtins.print

        def spy(*a, **kw):
            self.printed.append(" ".join(str(x) for x in a))

        builtins.print = spy                                     # type: ignore[assignment]
        self.addCleanup(setattr, builtins, "print", real)

    def test_serve_prints_the_only_url_that_opens_the_panel(self):
        seen: dict[str, object] = {}

        def fake_serve(workspace, **kw):
            seen["kw"] = kw
            url = f"http://127.0.0.1:{kw.get('port') or 4321}/?token=abc"
            if kw.get("ready"):
                kw["ready"](url)
            return object(), object()

        web.serve = fake_serve                                  # type: ignore[assignment]
        self.assertEqual(cli._serve_cockpit(self.ws, 0), 0)
        blob = "\n".join(self.printed)
        self.assertIn("127.0.0.1", blob)
        self.assertIn("token=", blob, "the printed URL was unusable without the token")
        self.assertIn(str(self.ws), blob, "the panel did not say which project it was watching")
        self.assertEqual(seen["kw"]["port"], 0)

    def test_an_occupied_port_names_the_number_and_the_fix(self):
        def busy(workspace, **kw):
            raise OSError(98, "Address already in use")

        web.serve = busy                                        # type: ignore[assignment]
        self.assertEqual(cli._serve_cockpit(self.ws, 8765), 2)
        blob = "\n".join(self.printed)
        self.assertIn("8765", blob)
        self.assertIn("--port", blob, "the refusal did not offer the way out")

    def test_a_refused_bind_is_reported_not_raised(self):
        def refused(workspace, **kw):
            raise web.Refused(400, "the cockpit binds to loopback only")

        web.serve = refused                                     # type: ignore[assignment]
        self.assertEqual(cli._serve_cockpit(self.ws, 8765), 2)
        self.assertIn("loopback", "\n".join(self.printed))

    def test_the_parser_answers_serve_and_port_and_nothing_exposing_the_box(self):
        from gamebuilder.cli import build_parser

        p = build_parser()
        ns = p.parse_args(["console", "--serve", "--port", "0", "--dir", "."])
        self.assertTrue(ns.serve)
        self.assertEqual(ns.port, 0)
        console_parser = p._subparsers._group_actions[0].choices["console"]          # noqa: SLF001
        self.assertFalse(any(a.dest == "host" for a in console_parser._actions),      # noqa: SLF001
                         "a --host flag would make the loopback rule a suggestion")


class PadTests(unittest.TestCase):
    """The controller is the whole control surface, so the controller gets audited.

    A game's Controls screen is a promise: *this button does this*. Three failures would make the pad
    a lie — a control with no command behind it, a command the harness offers that no control reaches,
    and a control drawn but not wired (or wired and never drawn). All three are checked here. The
    geometry lives in the served table rather than in the page, so there is no second vocabulary to
    drift: what the server places is what the browser draws, and what it does not place does not exist.
    """

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = _project(Path(self._tmp.name), built=True)
        self.served = _cockpit(self.ws).state()["pad"]

    def test_every_control_on_the_pad_does_something(self):
        keys = {a.key for a in ACTIONS}
        for b in self.served:
            if b["kind"] == "action":
                self.assertIn(b["key"], keys,
                              f"[{b['button']}] claims to run key {b['key']!r}, which is not a command")
            else:
                self.assertTrue(b["key"].startswith("nav-"),
                                f"[{b['button']}] is neither a command nor a panel movement")

    def test_every_command_the_panel_offers_has_a_control(self):
        bound = {b["key"] for b in self.served if b["kind"] == "action"}
        orphan = {a.key for a in ACTIONS} - bound
        self.assertFalse(orphan,
                         f"keys {sorted(orphan)} exist but no control reaches them — a feature nobody "
                         f"can find is a feature nobody uses")

    def test_the_pad_offers_nothing_the_console_forbids(self):
        table = {a.key: " ".join(a.argv).lower() for a in ACTIONS}
        for b in self.served:
            if b["kind"] != "action":
                continue
            verbs = table.get(b["key"], "")
            for forbidden in ("push", "rollback", "reset", "clean", "shell", "exec", "rm "):
                self.assertNotIn(forbidden, verbs, f"[{b['button']}] would offer {forbidden!r}")

    def test_every_control_is_placed_inside_the_pad(self):
        """A binding the renderer cannot place is a control the operator never sees."""
        for b in self.served:
            self.assertTrue(b["x"] and b["y"], f"[{b['button']}] has no position on the pad")
            self.assertTrue(0 < b["x"] < 440 and 0 < b["y"] < 250,
                            f"[{b['button']}] is drawn outside the pad ({b['x']},{b['y']})")
        placed = {(b["x"], b["y"]) for b in self.served}
        self.assertEqual(len(placed), len(self.served), "two controls share one position")

    def test_the_page_holds_no_geometry_and_no_bindings_of_its_own(self):
        """The drawing vocabulary is the server's; the page only obeys it."""
        js = _script()
        self.assertNotIn("GEO", js, "the page kept its own pad geometry — it will drift from the table")
        self.assertNotIn('fireKey("', js,
                         "the page fires a hard-coded key instead of asking the pad what it is bound to")
        self.assertIn("LIVE=newSet(PAD.map(b=>b.key))".replace(" ", ""), js.replace(" ", ""),
                      "the page decides which keys are live itself instead of asking the pad")

    def test_the_controls_screen_is_the_first_thing_you_see(self):
        """Like a game: you meet the controller before you have to explore for it."""
        page = web._PAGE
        self.assertIn('id="controls-help"', page)
        self.assertIn("press any key to start", page)
        self.assertIn('localStorage.getItem("gb-seen")!=="1"', page,
                      "the controls screen is not shown to a first-time operator")
        self.assertLess(page.index('id="controlscard"'), page.index('class="hud"'),
                        "the pad is not the first thing on the screen")
        # and the pad is drawn from the state's own controls, not a list the page keeps for itself
        self.assertIn("padSVG(el(\"pad\"),PAD)", page)

    def test_the_pages_script_actually_parses(self):
        """The cheapest real check there is: hand the page's JavaScript to a JavaScript engine."""
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("no js engine on this box to check the page against")
        src = Path(tempfile.mkdtemp()) / "panel.js"
        src.write_text(_script(), encoding="utf-8")
        proc = subprocess.run([node, "--check", str(src)], capture_output=True, timeout=60, text=True)
        self.assertEqual(proc.returncode, 0, f"the panel's own script does not parse:\n{proc.stderr}")


def _script() -> str:
    m = re.search(r"<script>(.*)</script>", web._PAGE, re.S)
    assert m, "the page has no script block"
    return m.group(1)


class NextMoveTests(unittest.TestCase):
    """The ▶ button: it must name the work the loop would actually run, or offer nothing at all."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = _project(Path(self._tmp.name), built=True)

    def _roadmap(self, features: list[dict], seed: str = "a newsroom sim on a dying relay") -> None:
        (self.ws / ".gamebuilder").mkdir(exist_ok=True)
        (self.ws / ".gamebuilder" / "roadmap.json").write_text(
            json.dumps({"seed": seed, "title": "newswire", "created": 1.0, "features": features}),
            encoding="utf-8")

    def test_the_button_offers_the_feature_the_loop_will_run(self):
        """The panel and the factory must not point at different pieces of work."""
        from gamebuilder.core.roadmap import Roadmap

        self._roadmap([{"id": "boot", "title": "the newsroom boots", "status": "done"},
                       {"id": "typewriter", "title": "the reporter types with weight", "status": "planned"},
                       {"id": "deadline", "title": "the deadline closes the story", "status": "planned"}])
        expected = Roadmap(self.ws / ".gamebuilder" / "roadmap.json", repair_on_corrupt=False).next()
        nxt = _cockpit(self.ws).state()["next"]
        self.assertIsNotNone(expected)
        self.assertEqual(nxt["label"], expected.title)
        self.assertEqual(nxt["feature"], expected.id)
        self.assertEqual(nxt["key"], "1", "a planned feature offered no way to run it")

    def test_an_unplanned_project_gets_no_button(self):
        """A control that cannot succeed is not a control; starting the first brief is typed."""
        nxt = _cockpit(self.ws).state()["next"]
        self.assertEqual(nxt["key"], "")
        self.assertIn("gamebuilder factory", nxt["command"])
        self.assertIn(str(self.ws), nxt["command"], "the panel did not name the project to start")

    def test_a_finished_plan_says_so_rather_than_offering_work(self):
        self._roadmap([{"id": "boot", "title": "the newsroom boots", "status": "done"}])
        nxt = _cockpit(self.ws).state()["next"]
        self.assertEqual((nxt["key"], nxt["done"]), ("", True))

    def test_a_torn_plan_says_it_could_not_read_it(self):
        """The bug this test exists for: the first draft guessed at an API, swallowed the
        AttributeError, and told every planned project it had nothing queued."""
        (self.ws / ".gamebuilder").mkdir(exist_ok=True)
        (self.ws / ".gamebuilder" / "roadmap.json").write_text("{not json at all", encoding="utf-8")
        nxt = _cockpit(self.ws).state()["next"]
        self.assertEqual(nxt["key"], "", "the panel offered to build from a plan it could not read")
        self.assertIn("roadmap", nxt["command"].lower())

    def test_the_factory_continues_a_plan_without_retyping_the_seed(self):
        """"Build the next feature" has to be expressible, or the panel cannot offer it."""
        from gamebuilder import cli

        self._roadmap([{"id": "typewriter", "title": "the reporter types with weight",
                        "status": "planned"}])
        ns = cli.build_parser().parse_args(["factory", "--dir", str(self.ws), "--features", "1"])
        self.assertEqual(ns.seed, [])
        self.assertEqual(cli._continuation_seed(
            __import__("gamebuilder.core.roadmap", fromlist=["Roadmap"]).Roadmap(
                self.ws / ".gamebuilder" / "roadmap.json", repair_on_corrupt=False)),
            "a newsroom sim on a dying relay")

    def test_an_unplanned_factory_run_refuses_naming_the_line_to_type(self):
        import io

        from gamebuilder import cli

        empty = _project(Path(self._tmp.name) / "fresh")
        err = io.StringIO()
        import contextlib
        with contextlib.redirect_stderr(err):
            rc = cli.main(["factory", "--dir", str(empty)])
        self.assertEqual(rc, 2, "an empty project accepted a run with nothing to build")
        self.assertIn("gamebuilder factory", err.getvalue())
        self.assertIn(str(empty), err.getvalue(), "the refusal did not name the project")


if __name__ == "__main__":
    unittest.main()
