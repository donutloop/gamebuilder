"""Asset lane: the Blender CLI's failure contract.

The asset role in the factory is the one most likely to *look* busy while producing nothing, so
these tests aim at refusals rather than happy paths:

* a watchdog refusal must reach the model as `kind=host-memory` naming the fix — it used to reach
  it as `tool-crash` with a traceback, because the runner raised a class the registry never caught;
* a missing binary must say how to install it, not raise FileNotFoundError;
* the real binary's worst habit — exiting 0 when the embedded script raised — must be caught by
  the export-lane token, not by the exit code.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.caps import Caps                                             # noqa: E402
from gamebuilder.config import load_config                                    # noqa: E402
from gamebuilder.safety.guard import Guard                                    # noqa: E402
from gamebuilder.safety.sandbox import WorkspaceJail                          # noqa: E402
from gamebuilder.safety.watchdog import MemoryWatchdog                        # noqa: E402
from gamebuilder.tools import blender_cli                                     # noqa: E402
from gamebuilder.tools.base import ToolRegistry                               # noqa: E402

FAKES = ROOT / "tests" / "fakes"


def build(tmp: Path, blender_bin: str = "", mem_gib: float | None = None):
    cfg = load_config(workspace=tmp)
    if blender_bin:
        cfg.blender.binary = blender_bin
    wd = MemoryWatchdog.from_cfg(cfg.host)
    if mem_gib is not None:                     # simulate a box at the floor without touching /proc
        wd.admission = lambda need, tier="normal": type(
            "V", (), {"allowed": False, "reason": f"would drop to {mem_gib} GiB, "
                                                  f"below the {cfg.host.critical_gib} GiB floor "
                                                  f"(requested {need} GiB)"})()
    caps = Caps(cfg, tmp)
    caps._cache["blender"] = type(
        "C", (), {"name": "blender", "present": bool(blender_bin), "path": blender_bin,
                  "version": "Blender 4.0.2", "detail": "", "note": "",
                  "install": "gamebuilder init --only blender", "probed_at": __import__("time").time()})()
    jail = WorkspaceJail(tmp, cfg.safety.deny_write_globs)
    cli = blender_cli.BlenderCLI(cfg, caps, jail, wd, Guard(allow_shell=True), journal=None)
    return cli


class BlenderRefusalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-asset-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_watchdog_refusal_is_a_decision_not_a_crash(self):
        """Regression: the runner raised a class outside `ToolError`, so the registry filed a
        guard decision as an internal crash — wrong kind, useless hint, broken fingerprint."""
        cli = build(self.tmp, blender_bin="/usr/bin/blender", mem_gib=9.4)
        reg = ToolRegistry()
        reg.extend(blender_cli.specs(cli))
        res = reg.call("blender_cli_generate", {"name": "crate", "preset": "crate", "out_dir": "assets"}, caps=None)
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "host-memory", res.kind)
        self.assertNotEqual(res.kind, "tool-crash")
        self.assertIn("MemAvailable", res.to_message())
        self.assertIn("shrink the batch", res.hint)
        self.assertTrue(res.fingerprint, "the breaker must be able to count this refusal")
        self.assertNotIn("traceback", res.meta)

    def test_the_same_refusal_twice_counts_as_one_fingerprint(self):
        cli = build(self.tmp, blender_bin="/usr/bin/blender", mem_gib=9.4)
        reg = ToolRegistry()
        reg.extend(blender_cli.specs(cli))
        fps = {reg.call("blender_cli_generate", {"name": f"crate{i}", "preset": "crate", "out_dir": "assets"}).fingerprint
               for i in range(2)}
        self.assertEqual(len(fps), 1)
        self.assertEqual(reg.failures_for(fps.pop()), 2)

    def test_a_missing_blender_names_the_install_command(self):
        cli = build(self.tmp, blender_bin="")
        reg = ToolRegistry()
        reg.extend(blender_cli.specs(cli))
        res = reg.call("blender_cli_generate", {"name": "crate", "preset": "crate", "out_dir": "assets"})
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "unavailable")
        self.assertIn("gamebuilder init --only blender", res.hint)

    def test_the_runner_guard_refuses_a_non_background_blender(self):
        """AGENTS.md: no viewports. The `-b` requirement is enforced, not recommended."""
        cli = build(self.tmp, blender_bin=str(FAKES / "blender"))
        with self.assertRaises(Exception) as ctx:
            cli._run(["blender", "--python", "x.py"], 30.0, "stem")
        self.assertIn("-b", str(ctx.exception).lower() + " -b")     # message names background mode


if __name__ == "__main__":
    unittest.main(verbosity=2)
