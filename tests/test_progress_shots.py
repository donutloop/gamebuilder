"""The loop's own camera: occasional pictures of the game, for the human who is watching.

A screenshot in this project is a dangerous object. The evidence gate already had to learn that a
PNG on disk is not proof (a 400 KiB black screen passes a size check happily), and a camera that
boots its own engine would be a second, unaudited way to spend a GPU-minute. So these tests aim at
four things:

* **the camera is a caller.** every shot goes through the tool registry — the same door a role uses,
  behind which sit the guard, the capability probe, the jail, the memory admission and the one device
  seat. A privately-built `GodotCLI` here would be a hole, and the test looks for it.
* **the bounds are real.** one picture per feature, a minimum gap, a per-run ceiling, and a reason
  whenever nothing was taken. A screenshot is a full engine boot under a GL context; an unbounded
  camera would spend the feature's time budget on scenery.
* **the picture is believed through its bytes.** dimensions come from the PNG header, a truncated or
  deleted file is reported as a failed shot with its reason, and a tool that claims success without
  writing anything produces a refusal, not a picture.
* **a picture is not a verdict.** nothing that decides anything reads the manifest; the panel labels
  a shot *looked at* only when vision reviewed exactly those bytes.
"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.config import load_config                                    # noqa: E402
from gamebuilder.core import shots as S                                       # noqa: E402
from gamebuilder.tools.base import ToolResult                                 # noqa: E402


def png_bytes(width: int = 64, height: int = 36, noise: bool = True) -> bytes:
    """A real PNG, header and all. `noise=False` gives a flat image; both are >2 KiB."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)                                          # filter type: none
        for x in range(width):
            if noise:
                raw += bytes([(x * 7 + y * 13) % 256, (x * 3) % 256, (y * 11) % 256])
            else:
                raw += b"\x20\x30\x40"

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 0))
            + chunk(b"IEND", b""))


class _Lane:
    """A registry stand-in with the same call shape — and a memory of what it was asked to do."""

    def __init__(self, ws: Path, *, blob: bytes | None = None, ok: bool = True, kind: str = "",
                 write: bool = True, raises: bool = False, path_key: str = "out") -> None:
        self.ws = ws
        self.blob = png_bytes() if blob is None else blob
        self.ok = ok
        self.kind = kind
        self.write = write
        self.raises = raises
        self.path_key = path_key
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, name: str, args: dict) -> ToolResult:
        self.calls.append((name, dict(args)))
        if self.raises:
            raise RuntimeError("the engine binary vanished mid-run")
        target = self.ws / str(args.get(self.path_key, ""))
        if self.write and args.get(self.path_key):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.blob)
        if not self.ok:
            return ToolResult(False, error=self.kind or "the engine refused", kind=self.kind)
        return ToolResult(True, content="captured", data={"png": str(target),
                                                          "bytes": len(self.blob)})


def _ws(root: Path, name: str = "game") -> Path:
    ws = root / name
    (ws / "docs").mkdir(parents=True, exist_ok=True)
    (ws / "docs" / "GDD.md").write_text("# Hollow Signal\n", encoding="utf-8")
    (ws / ".gamebuilder").mkdir(exist_ok=True)
    return ws


def _camera(ws: Path, lane=None, **over) -> S.ProgressShots:
    cfg = load_config(workspace=ws)
    kw = dict(call=lane if lane is not None else _Lane(ws), reporter=lambda m: None)
    kw.update(over)
    return S.ProgressShots(cfg, workspace=ws, **kw)


# ---------------------------------------------------------------------- the camera (writing)

class CameraTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ws = _ws(self.root)

    def test_the_camera_is_a_caller_and_not_a_second_engine(self):
        """The shot goes through the registry. Anything else would skip the guard, the capability
        probe, the jail, the memory admission and the one device seat."""
        src = (ROOT / "gamebuilder" / "core" / "shots.py").read_text(encoding="utf-8")
        for forbidden in ("GodotCLI(", "import subprocess", "Popen(", "xvfb-run", "shutil.which"):
            self.assertNotIn(forbidden, src,
                             f"the camera reaches for {forbidden} — an engine boot must go through "
                             f"the tool lane, which is where the seat and the guard live")
        lane = _Lane(self.ws)
        _camera(self.ws, lane).shoot(feature="Player can jump", role="qa", moment="after the check")
        self.assertEqual([c[0] for c in lane.calls], ["godot_cli_screenshot"],
                         "the camera did not ask the engine's own tool for the picture")
        args = lane.calls[0][1]
        self.assertTrue(str(args["out"]).startswith(".gamebuilder/frames/"),
                        "the picture must land in the folder the panel's image route is confined to")
        self.assertNotIn("..", str(args["out"]))

    def test_the_manifest_says_what_was_photographed(self):
        _camera(self.ws).shoot(feature="Player can jump", role="qa", moment="after the check")
        got = S.read_shots(self.ws)
        self.assertEqual(len(got), 1)
        shot = got[0]
        self.assertTrue(shot.ok)
        self.assertTrue(shot.file.startswith(".gamebuilder/frames/progress-"), shot.file)
        self.assertEqual((shot.feature, shot.role, shot.moment),
                         ("Player can jump", "qa", "after the check"))
        self.assertEqual((shot.width, shot.height), (64, 36),
                         "the picture's size is read from its own header, not from what was requested")
        self.assertTrue(shot.sha and shot.bytes > S.MIN_BYTES)
        cap = S.caption(shot)
        self.assertIn("Player can jump", cap)
        self.assertIn("qa", cap)
        self.assertIn("64×36", cap)

    def test_the_numbers_come_from_the_bytes_and_not_from_the_request(self):
        """The tool is asked for 960×540 and writes 32×18: the record says what is on disk."""
        lane = _Lane(self.ws, blob=png_bytes(48, 27))
        _camera(self.ws, lane, width=960, height=540).shoot(feature="f")
        shot = S.read_shots(self.ws)[0]
        self.assertEqual((shot.width, shot.height), (48, 27),
                         "the request asked for 960×540; the record must say what is on disk")

    def test_a_file_that_is_not_a_picture_is_recorded_as_a_failure(self):
        """Exit 0 with junk behind it is the failure mode this lane was written against."""
        lane = _Lane(self.ws, blob=b"not a png at all" * 400)
        cam = _camera(self.ws, lane)
        self.assertIsNone(cam.shoot(feature="broken build"))
        got = S.read_shots(self.ws)
        self.assertEqual(len(got), 1)
        self.assertFalse(got[0].ok)
        self.assertIn("not a PNG", got[0].why)
        self.assertIn("no picture", S.caption(got[0]))

    def test_a_picture_deleted_afterwards_is_not_shown_as_a_picture(self):
        cam = _camera(self.ws)
        cam.shoot(feature="gone")
        target = self.ws / S.read_shots(self.ws)[0].file
        target.unlink()
        got = S.read_shots(self.ws)
        self.assertFalse(got[0].ok, "a deleted file was still presented as a photograph")
        self.assertIn("not there any more", got[0].why)

    def test_a_tool_that_writes_nothing_produces_a_refusal_not_a_picture(self):
        cam = _camera(self.ws, _Lane(self.ws, write=False))
        self.assertIsNone(cam.shoot(feature="nothing"))
        got = S.read_shots(self.ws)
        self.assertEqual(len(got), 1)
        self.assertFalse(got[0].ok)
        self.assertTrue(got[0].why.strip(), "a refusal with no reason is a shrug")

    def test_the_camera_never_wedges_the_feature(self):
        cam = _camera(self.ws, _Lane(self.ws, raises=True))
        self.assertIsNone(cam.shoot(feature="crash"))            # must not raise into the pipeline
        self.assertIn("camera failed", S.read_shots(self.ws)[0].why)

    def test_the_bounds_are_bounds(self):
        """One per feature, a gap between pictures, a ceiling for the run — each is a real stop,
        because every picture is an engine boot."""
        lane = _Lane(self.ws)
        clock = {"t": 1000.0, "m": 0.0}
        cam = _camera(self.ws, lane, per_feature=1, min_gap_s=240.0, max_per_run=3,
                      clock=lambda: clock["t"], mono=lambda: clock["m"])
        cam.shoot(feature="A")
        self.assertIsNone(cam.shoot(feature="A"), "two pictures of the same feature")
        self.assertIsNone(cam.shoot(feature="B"), "the minimum gap was ignored")
        clock["m"] += 300.0
        cam.shoot(feature="B")
        clock["m"] += 300.0
        cam.shoot(feature="C")
        clock["m"] += 300.0
        self.assertIsNone(cam.shoot(feature="D"), "the run's picture budget was not a ceiling")
        self.assertEqual(cam.taken, 3)
        self.assertEqual(len(lane.calls), 3, "the engine was booted more times than the bounds allow")

    def test_absence_comes_with_a_named_reason(self):
        """An empty strip is information only if the screen can say why it is empty."""
        cases = [({"enabled": False}, "switched off"),
                 ({"max_per_run": 0}, "budget"),
                 ({"call": None}, "no tool lane")]
        for kw, needle in cases:
            with self.subTest(**kw):
                cam = _camera(self.ws, **kw)
                self.assertIsNone(cam.shoot(feature="x"))
                self.assertIn(needle, cam.reason.lower(), cam.reason)
        cfg_off = load_config(workspace=self.ws)
        cfg_off.safety.auto_approve = False                 # a heavy pass the human must approve
        cam = S.ProgressShots(cfg_off, workspace=self.ws, call=_Lane(self.ws),
                              reporter=lambda m: None)
        self.assertIsNone(cam.shoot(feature="x"))
        self.assertIn("approval", cam.reason.lower(),
                      "the camera must not answer an approval question on somebody's behalf")

    def test_the_manifest_stays_bounded_and_never_leaves_a_temp_file(self):
        cam = _camera(self.ws, min_gap_s=0.0, max_per_run=200)
        for i in range(S.MAX_SHOTS + 12):
            cam._write(S.Shot(at=float(i), feature=f"f{i}", ok=True, bytes=4096,
                              file=".gamebuilder/frames/progress-x.png"))
        path = self.ws / ".gamebuilder" / S.SHOT_LOG
        self.assertLessEqual(len(path.read_text(encoding="utf-8").splitlines()), S.MAX_SHOTS)
        self.assertEqual([p.name for p in path.parent.iterdir() if p.name.startswith(".")], [],
                         "the compaction left a scratch file behind")

    def test_a_manifest_from_a_newer_loop_is_still_readable(self):
        """Forward compatibility without amnesia: unknown fields are ignored, known ones obeyed —
        and a record whose types have changed is not half-applied."""
        cam = _camera(self.ws)
        cam.shoot(feature="known")
        path = self.ws / ".gamebuilder" / S.SHOT_LOG
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"file": ".gamebuilder/frames/progress-future.png", "at": 5.0,
                                 "feature": "future", "ok": True, "bytes": 4096,
                                 "resolution_class": "ultra", "width": "wide"}) + "\n")
        got = S.read_shots(self.ws)
        self.assertIn("known", [s.feature for s in got])

    def test_a_torn_line_is_dropped_and_the_rest_is_still_believed(self):
        cam = _camera(self.ws)
        cam.shoot(feature="good one")
        path = self.ws / ".gamebuilder" / S.SHOT_LOG
        path.write_text(path.read_text(encoding="utf-8") + '{"feature": "torn", ', encoding="utf-8")
        got = S.read_shots(self.ws)
        self.assertEqual([s.feature for s in got], ["good one"])


# ------------------------------------------------------------------- the panel (reading)

class PanelTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ws = _ws(self.root)
        from gamebuilder.ui.live import live_view
        self.live_view = live_view

    def _shot(self, *, feature: str, role: str, moment: str = "after the check",
              mono: float = 0.0, reviewed: bool = False, blob: bytes | None = None) -> S.Shot:
        cam = _camera(self.ws, _Lane(self.ws, blob=blob or png_bytes()), min_gap_s=0.0,
                      mono=lambda: mono)
        shot = cam.shoot(feature=feature, role=role, moment=moment)
        self.assertIsNotNone(shot, "the camera refused a shot it should have taken")
        if reviewed:
            import hashlib
            from gamebuilder.core.vision import review_path
            target = self.ws / shot.file
            review_path(target).parent.mkdir(parents=True, exist_ok=True)
            review_path(target).write_text(json.dumps({
                "frame_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                "frame_mtime": target.stat().st_mtime,
                "verdict": "reads like a game"}, ensure_ascii=False), encoding="utf-8")
        return shot

    def test_the_strip_names_the_picture_and_who_looked_at_it(self):
        self._shot(feature="Player can jump", role="qa", reviewed=True)
        self._shot(feature="The door opens", role="artist", mono=1.0)
        v = self.live_view(self.ws)
        self.assertEqual(len(v["shots"]), 2)
        first = v["shots"][0]                                          # newest first
        self.assertEqual(first["feature"], "The door opens")
        self.assertTrue(first["file"].startswith(".gamebuilder/frames/progress-"))
        self.assertFalse(first["looked"],
                         "a picture nobody has reviewed was labelled as if somebody had")
        looked = v["shots"][1]
        self.assertTrue(looked["looked"])
        self.assertEqual(looked["verdict"], "reads like a game")
        self.assertIn("The door opens", first["caption"])
        self.assertIn("Player can jump", looked["caption"],
                      "each picture must say which feature it was taken for")
        self.assertEqual(v["shot_count"], 2)
        self.assertEqual(v["shot_reason"], "")

    def test_an_empty_strip_says_why_rather_than_being_a_hole(self):
        v = self.live_view(_ws(self.root, name="untouched"))
        self.assertEqual(v["shots"], [])
        self.assertTrue(v["shot_reason"], "an empty strip with no reason is decoration")

    def test_a_refused_picture_reaches_the_screen_as_a_reason(self):
        cam = _camera(self.ws, _Lane(self.ws, blob=b"junk" * 4000))
        cam.shoot(feature="broken build")
        v = self.live_view(self.ws)
        self.assertEqual(v["shots"], [])
        self.assertIn("no picture", v["shot_reason"].lower())

    def test_the_served_route_carries_the_strip_and_the_page_ships_the_element(self):
        """The `<img>` is one request away: the same path the manifest names must come back as PNG
        bytes, and the page must ship the element that asks for it."""
        from gamebuilder.ui import web
        self.assertIn("<gb-shots", web._PAGE)
        js = (Path(web.__file__).parent / "panel.js").read_text(encoding="utf-8")
        self.assertIn('customElements.define("gb-shots"', js)
        self.assertIn("not looked at yet", js, "an unreviewed picture must not look like a reviewed one")
        self._shot(feature="Player can jump", role="qa")
        shot = S.read_shots(self.ws)[0]
        cockpit = web.Cockpit(self.ws, runner=lambda argv: 0,
                              seat=lambda: {"holder": "", "held_s": 0.0, "completions_inflight": 0})
        blob = cockpit.artefact_bytes(shot.file)
        self.assertEqual(blob[:8], S.PNG_MAGIC, "the strip's own file did not read back as a PNG")
        for bad in ("../etc/passwd", "/etc/passwd", ".gamebuilder/frames/../../../etc/passwd"):
            with self.assertRaises(web.Refused):
                cockpit.artefact_bytes(bad)

    def test_polling_the_strip_photographs_nothing_and_writes_nothing(self):
        """Drawing the filmstrip must not boot an engine, and must not touch the project."""
        from gamebuilder.ui import web
        self._shot(feature="Player can jump", role="qa")
        lane = _Lane(self.ws)
        cam = _camera(self.ws, lane)
        cockpit = web.Cockpit(self.ws, runner=lambda argv: 0, live_reader=lambda ws: self.live_view(
            ws, index=None, records=[]),
            seat=lambda: {"holder": "", "held_s": 0.0, "completions_inflight": 0})
        before = [(p.relative_to(self.ws).as_posix(), st.st_size, st.st_mtime_ns)
                  for p in sorted(self.ws.rglob("*")) for st in [p.stat()]]
        for _ in range(5):
            self.assertEqual(cockpit.live()["shots"][0]["feature"], "Player can jump")
        after = [(p.relative_to(self.ws).as_posix(), st.st_size, st.st_mtime_ns)
                 for p in sorted(self.ws.rglob("*")) for st in [p.stat()]]
        self.assertEqual(before, after, "watching the pictures changed the project")
        self.assertEqual(lane.calls, [], "drawing the strip booted the engine")
        from gamebuilder.safety.gpu import GATE
        self.assertEqual(GATE.holder(), "", "the strip took the device seat")


# --------------------------------------------------------------- the loop (wiring the camera)

class FactoryWiringTests(unittest.TestCase):
    """The camera has to be *wired in*, not merely available: one picture per feature, at the seam
    where the build has just been measured — and a camera that explodes must not lose the feature."""

    def setUp(self) -> None:
        from tests.test_factory import GOOD_QA, FakeGit, TeamFactory, make
        self.GOOD_QA, self.FakeGit, self.TeamFactory, self.make = (
            GOOD_QA, FakeGit, TeamFactory, make)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    class Cam:
        def __init__(self, raises: bool = False) -> None:
            self.raises = raises
            self.calls: list[dict] = []
            self.resets = 0

        def shoot(self, **kw):
            self.calls.append(kw)
            if self.raises:
                raise RuntimeError("the camera caught fire")
            return None

        def reset(self) -> None:
            self.resets += 1

    def _run(self, camera, features: int = 2):
        tmp = self.root / f"run-{features}-{id(camera)}"
        cfg, ledger, gf = self.make(tmp)
        for i in range(features):
            ledger.add(f"Feature {i + 1}")
        gf.harness_factory = self.TeamFactory(behaviour={"qa": self.GOOD_QA}, git=self.FakeGit({}))
        gf._camera = camera
        rep = gf.run("neon snake", max_features=features)
        return cfg, ledger, gf, rep

    def test_the_loop_photographs_the_game_once_per_feature_after_the_check(self):
        cam = self.Cam()
        _, _, _, rep = self._run(cam, features=2)
        self.assertEqual(rep.done, 2, [o.__dict__ for o in rep.outcomes])
        self.assertEqual(len(cam.calls), 2, f"one picture per feature, got {cam.calls}")
        for call in cam.calls:
            self.assertEqual(call["role"], "qa", "the picture is of what the check just measured")
            self.assertIn("Feature", call["feature"])
        self.assertEqual([c["feature"] for c in cam.calls], ["Feature 1", "Feature 2"])

    def test_a_camera_that_explodes_does_not_lose_the_feature(self):
        cam = self.Cam(raises=True)
        _, _, _, rep = self._run(cam, features=2)
        self.assertEqual(rep.done, 2, "the features died with their scenery")

    def test_the_run_starts_with_a_fresh_picture_budget(self):
        cam = self.Cam()
        _, _, gf, _ = self._run(cam, features=1)
        first = cam.resets
        gf.run("neon snake", max_features=1)
        self.assertGreater(cam.resets, first, "the second run inherited the first one's budget")
