"""The installer lane (`python -m gamebuilder.install`) — the door `make install` drives.

Why this file exists: the one-command cutover deleted `gamebuilder init` but left the Makefile
calling it, so `make install` printed `no such command: 'init'` three times and installed **no engine**
while still ending "ok: all modules import". The recipe-shape tests live in `test_install_audit.py` /
`test_toolchain.py`; these cover the module the recipes call, and the two properties that made the
silent install possible:

* the plan is a plan — nothing is downloaded until `--apply` is asked for;
* the exit code means what AGENTS.md says it means (0 verified, 1 still missing, 3 the network),
  because `make toolchain` is the CI/resume entry point and a swallowed code is how a box with no
  godot gets called installed.
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder import cli, install, toolchain                          # noqa: E402


class QuietCaps:
    """The capability table without booting an engine: the installer only asks what is present."""

    def __init__(self, cfg, workspace=None, **kw):
        pass

    def refresh(self, spawn=None):
        return self

    def all(self):
        return [self.get(n) for n in ("godot", "git-lfs", "xvfb", "blender")]

    def get(self, name):
        from gamebuilder.caps import CapInfo
        import time
        return CapInfo(name=name, present=False, detail="not probed", probed_at=time.time())


class _AllPresent(QuietCaps):
    """A healthy box: every lane answers when asked."""

    def get(self, name):
        from gamebuilder.caps import CapInfo
        import time
        return CapInfo(name=name, present=True, path=f"/usr/bin/{name}",
                       version=f"{name} 1.0", probed_at=time.time())


class _Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-install-"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.patches = [
            mock.patch.object(install, "Caps", QuietCaps),
            mock.patch.object(install.toolchain, "preflight", lambda hosts: (True, [])),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def _run(self, argv, apply_result=None):
        """Run the installer with the network and the engine probes taken out."""
        def fake_apply(steps, **kw):
            for st in steps:
                if st.runnable:
                    if apply_result is None:
                        st.ok, st.result = True, "measured: fake binary"
                    else:
                        st.ok, st.fault, st.result = False, apply_result, apply_result.line()
            return steps
        buf = io.StringIO()
        with mock.patch.object(install.toolchain, "apply_plan", fake_apply):
            with contextlib.redirect_stdout(buf):
                code = install.run(argv, cwd=self.tmp)
        return code, buf.getvalue()


class PlanTests(_Case):
    def test_a_plan_downloads_nothing(self):
        """`--only` without `--apply` is a printout. A "plan" that installs is the incident."""
        with mock.patch.object(install.toolchain, "apply_plan",
                               side_effect=AssertionError("a plan must not apply anything")):
            buf = io.StringIO()
            with mock.patch.object(install, "Caps", QuietCaps), contextlib.redirect_stdout(buf):
                code = install.run(["--only", "godot,git-lfs", "--dir", str(self.tmp)], cwd=self.tmp)
        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertIn("godot", out)
        self.assertIn("python -m gamebuilder.install --apply", out,
                      "the plan must name the one command that executes it")

    def test_a_successful_apply_still_reprobes_rather_than_believing_itself(self):
        """The old installer's exit code was the evidence; here the lane is asked again, by running it."""
        code, out = self._run(["--only", "git-lfs", "--apply"])
        self.assertEqual(code, 0, out)
        self.assertIn("measured: fake binary", out, "the step's own measurement, not just 'done'")
        self.assertIn("re-probing", out)
        self.assertIn("git-lfs", out.split("re-probing")[1],
                      "the re-probe row must come after the apply, from a fresh probe")
        import importlib
        self.assertIs(importlib.import_module("gamebuilder.install"), install,
                      "the door the Makefile calls is a module that actually runs")

    def test_net_check_reports_the_hosts_and_never_applies(self):
        seen = {}

        def preflight(hosts):
            seen["hosts"] = list(hosts)
            return True, []

        with mock.patch.object(install.toolchain, "preflight", preflight), \
                mock.patch.object(install.toolchain, "apply_plan",
                                  side_effect=AssertionError("--net-check may not apply")):
            buf = io.StringIO()
            with mock.patch.object(install, "Caps", QuietCaps), contextlib.redirect_stdout(buf):
                code = install.run(["--net-check", "--only", "git-lfs", "--dir", str(self.tmp)],
                                   cwd=self.tmp)
        self.assertEqual(code, 0)
        self.assertTrue(seen.get("hosts"), "apt mirrors count — the plan cannot work without them")


    def test_a_box_with_everything_present_is_told_so_not_told_to_apply(self):
        """`make doctor` lands on the plan path with nothing pending. Printing "run --apply" there is
        the confident-noise class of bug: an instruction that changes nothing."""
        with mock.patch.object(install, "Caps", _AllPresent), contextlib.redirect_stdout(io.StringIO()) as buf:
            code = install.run(["--only", "godot,git-lfs", "--dir", str(self.tmp)], cwd=self.tmp)
        out = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("nothing to do", out)
        self.assertNotIn("--apply", out, "an empty plan must not send the operator to apply it")


class ExitCodeTests(_Case):
    """AGENTS.md's contract, per exit code. `make toolchain` is a CI entry point."""

    def test_verified_present_is_zero(self):
        code, out = self._run(["--only", "git-lfs", "--apply"])
        self.assertEqual(code, 0, out)

    def test_a_step_still_missing_is_one(self):
        fault = toolchain.Fault(toolchain.K_HTTP, "404 on the release asset")
        code, out = self._run(["--only", "git-lfs", "--apply"], apply_result=fault)
        self.assertEqual(code, 1, out)
        self.assertIn("FAILED", out)
        self.assertIn("git-lfs", out)

    def test_a_network_fault_is_three_so_the_fix_is_later_not_new_flags(self):
        fault = toolchain.Fault(toolchain.K_DNS, "Temporary failure resolving 'github.com'")
        code, out = self._run(["--only", "git-lfs", "--apply"], apply_result=fault)
        self.assertEqual(code, 3, out)
        self.assertIn("retry", out, "a resumable failure must print the retry command")


class NotAProductVerbTests(unittest.TestCase):
    """The installer is the Makefile's door; the product still has exactly one subcommand."""

    def test_install_is_not_a_subcommand_and_is_never_a_brief(self):
        parser = cli.build_parser()
        names = set()
        for action in parser._actions:
            if isinstance(action, __import__("argparse")._SubParsersAction):
                names |= set(action.choices or {})
        self.assertEqual(names, {"autodiscovery"}, "one verb is the shipped surface")
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["install"])
        self.assertEqual(rc, 2, "`install` must not start a build, and must not be read as a brief")


if __name__ == "__main__":                                              # pragma: no cover
    unittest.main(verbosity=2)
