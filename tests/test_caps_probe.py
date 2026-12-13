"""The capability probe's own net: caching that hides a changed binary is worse than slow.

`_version_of` boots the engine to read a string, and the suite (and every `gamebuilder` command
that builds a Harness) used to pay 40-60 godot starts for one identical answer. The memo is
allowed because it is keyed on the **binary's identity** — resolved path, size, mtime — and not on
elapsed time, so `gamebuilder init` putting a new engine down is seen on the next probe. Failures
are never memoised: freezing "the binary did not answer" would keep a healthy box looking broken
until someone restarted it.

Both of those properties are asserted here against a fake binary file, so the test controls the
identity instead of agreeing with the cache.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import gamebuilder.caps as caps                                    # noqa: E402


class FakeRes:
    """Mirrors `util.procs.run_simple`'s result — including the fields the *failure* branch reads
    (`exit_code`, `timed_out`), which is the only reason this fake ever met the real thing."""

    def __init__(self, stdout="", stderr="", ok=True, exit_code=0, timed_out=False):
        self.stdout, self.stderr, self.ok = stdout, stderr, ok
        self.exit_code, self.timed_out = exit_code, timed_out


class ProbeMemoTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bin = self.root / "Godot_v4.7.2-stable_linux.arm64"
        self.bin.write_text("#!/bin/sh\necho x\n", encoding="utf-8")
        self.bin.chmod(0o755)
        self.ws_a = self.root / "a"
        self.ws_b = self.root / "b"
        self.ws_a.mkdir(), self.ws_b.mkdir()
        self.calls: list[list[str]] = []
        self.reply = FakeRes(stdout="4.7.2 (stable) Version")
        self._real = caps.run_simple
        caps.reset_probe_memo()
        self.addCleanup(caps.reset_probe_memo)

        def spy(argv, *a, **kw):
            self.calls.append([str(x) for x in argv])
            return self.reply

        caps.run_simple = spy
        self.addCleanup(lambda: setattr(caps, "run_simple", self._real))

    def _version(self, argv=None, cwd=None, **kw):
        return caps._version_of(argv or [str(self.bin), "--headless", "--version"],
                                cwd or self.ws_a, 5.0, **kw)

    def test_a_version_is_asked_from_the_binary_once_not_once_per_caller(self):
        """`share_across_workspaces=True` is the caller's claim that the answer is about the
        *binary*, not the project — version strings qualify, a per-project import probe does not."""
        first = self._version(share_across_workspaces=True)
        second = self._version(cwd=self.ws_b, share_across_workspaces=True)
        self.assertEqual(first, second)
        self.assertEqual(len(self.calls), 1,
                         f"a shared probe ran {len(self.calls)} times: {self.calls}")

    def test_a_probe_that_did_not_claim_sharing_is_asked_per_workspace(self):
        """The default is not shared, and the default is the safe one: a probe whose answer could
        depend on the project must not be served another project's verdict."""
        self._version()
        self._version(cwd=self.ws_b)
        self.assertEqual(len(self.calls), 2, "a per-project answer was shared between projects")

    def test_an_answer_is_not_shared_across_environments(self):
        """The probe's answer is a function of the binary *and* the environment it runs under. The
        fake forma in `tests/test_toolchain.py` is the case that found this: the same file answers
        the export-lane probe green normally and red with `GB_FAKE_SCULTA_APPROX=1`, and a memo
        keyed on the file replayed the green verdict — the asset lane reported itself working while
        the exporter was broken."""
        os.environ["GB_PROBE_TEST_MODE"] = "off"
        self.addCleanup(os.environ.pop, "GB_PROBE_TEST_MODE", None)
        self._version(share_across_workspaces=True)
        os.environ["GB_PROBE_TEST_MODE"] = "on"
        self._version(share_across_workspaces=True)
        self.assertEqual(len(self.calls), 2,
                         "an environment change was served the old verdict")

    def test_a_replaced_binary_is_asked_again(self):
        """The whole reason the key is the file's identity and not its age: an install must be
        visible without restarting anything."""
        self._version()
        self.bin.write_text("#!/bin/sh\necho newer-and-longer\n", encoding="utf-8")
        os.utime(self.bin, (int(self.bin.stat().st_atime) + 5, int(self.bin.stat().st_mtime) + 5))
        self._version()
        self.assertEqual(len(self.calls), 1 + 1, "a changed binary was served the old version")

    def test_a_failure_is_never_memoised(self):
        self.reply = FakeRes(stdout="", stderr="illegal instruction", ok=False)
        self.assertEqual(self._version(), "")
        self.reply = FakeRes(stdout="4.7.2 (stable) Version")
        self.assertEqual(self._version(), "4.7.2 (stable) Version",
                         "a blip got frozen as 'this engine does not answer'")
        self.assertEqual(len(self.calls), 2)

    def test_a_probe_that_reads_the_workspace_is_not_shared_across_it(self):
        argv = [str(self.bin), "--path", "res://whatever"]
        caps._version_of(argv, self.ws_a, 5.0, share_across_workspaces=False)
        caps._version_of(argv, self.ws_b, 5.0, share_across_workspaces=False)
        self.assertEqual(len(self.calls), 2,
                         "a workspace-dependent answer was served across workspaces")

    def test_the_memo_is_bounded(self):
        for i in range(caps._MEMO_MAX + 40):
            f = self.root / f"binary-{i}"
            f.write_text("x", encoding="utf-8")
            caps._version_of([str(f), "--version"], self.ws_a, 1.0)
        self.assertLessEqual(len(caps._VERSION_MEMO), caps._MEMO_MAX + 1)

    def test_reset_lets_the_installer_reprobe(self):
        self._version()
        caps.reset_probe_memo()
        self._version()
        self.assertEqual(len(self.calls), 2)

    def test_two_capability_tables_on_two_projects_boot_nothing_extra(self):
        """The regression this exists for: `make_cli()`/`Harness.build()` per test each rebuilt a
        `Caps`, and each one re-ran every version probe — 58 godot starts for one string."""
        from gamebuilder.caps import Caps
        from gamebuilder.config import load_config

        cfg = load_config(workspace=self.ws_a)
        cfg.godot.binary = str(self.bin)
        for ws in (self.ws_a, self.ws_b):
            c = Caps(load_config(workspace=ws), ws)
            c.godot_binary_override = None
            c._version([str(self.bin), "--headless", "--version"], ws, 5.0, share=True)
            c._version([str(self.bin), "--headless", "--version"], ws, 5.0, share=True)
        self.assertEqual(len(self.calls), 1, f"{len(self.calls)} boots for one version")


class ExportLaneMemoTests(unittest.TestCase):
    """The export-lane probe is the capability being sold, and its evidence is a real GLB on
    disk — so the spy must *write* the file the `--out` names, the way the real binary does.
    A memo that replayed a verdict for a binary that never wrote a file would be the lie."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.bin = Path(self._tmp.name) / "forma"
        self.bin.write_text("#!/bin/sh\n", encoding="utf-8")
        self.bin.chmod(0o755)
        self.ws = Path(self._tmp.name) / "proj"
        self.ws.mkdir()
        self.calls: list[list[str]] = []
        self.mode = "good"                       # good | silent | garbage
        self._real = caps.run_simple
        caps.reset_probe_memo()
        self.addCleanup(caps.reset_probe_memo)

        def spy(argv, *a, **kw):
            self.calls.append([str(x) for x in argv])
            argv = [str(x) for x in argv]
            out = None
            if "--out" in argv:
                out = Path(argv[argv.index("--out") + 1])
            if self.mode == "good" and out is not None:
                out.write_bytes(b"glTF" + b"\x00" * 60)
            elif self.mode == "garbage" and out is not None:
                out.write_bytes(b"NOT A GLB" * 16)
            return FakeRes(stdout="OK [1.8ms] parts=1\n", stderr="", ok=True)

        caps.run_simple = spy
        self.addCleanup(lambda: setattr(caps, "run_simple", self._real))

    def test_the_export_probe_is_asked_once_per_binary(self):
        self.assertTrue(caps.export_lane(str(self.bin), self.ws)[0])
        self.assertTrue(caps.export_lane(str(self.bin), self.ws)[0])
        self.assertEqual(len(self.calls), 1, "the export probe ran twice")

    def test_a_version_string_without_a_glb_is_not_a_green_lane(self):
        """The trap the old token existed for, in its new shape: exit 0 and a friendly stdout,
        but no file (or the wrong bytes) — the lane is red and says why."""
        self.mode = "silent"
        ok, detail = caps.export_lane(str(self.bin), self.ws)
        self.assertFalse(ok)
        self.assertIn("no GLB on disk", detail)
        self.mode = "garbage"
        ok2, _d2 = caps.export_lane(str(self.bin), self.ws)
        self.assertFalse(ok2, "magic bytes, not the extension")

    def test_a_broken_export_lane_is_asked_again_next_time(self):
        """Failures are never memoised: a binary that failed once (mid-upgrade) is asked again."""
        self.mode = "silent"
        self.assertFalse(caps.export_lane(str(self.bin), self.ws)[0])
        self.mode = "good"
        self.assertTrue(caps.export_lane(str(self.bin), self.ws)[0])
        self.assertEqual(len(self.calls), 2)


if __name__ == "__main__":                                          # pragma: no cover
    unittest.main()
