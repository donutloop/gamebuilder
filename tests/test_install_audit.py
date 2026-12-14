"""An install is only real if the box can build a game.

`make install` used to print a green tick on a node with no godot, no sculta and no git-lfs:
the audit stopped at "the python imports", and the toolchain bootstrap that would have fixed it
already existed in `cmd_init` + the dependency manifest — nothing called it. Both halves are
checked here with an engine that is deliberately absent, which is the only way to test an audit
whose whole job is to fail in that case.

No network, no sudo, no engine installs: the probe is injected, and the Makefile is inspected
with `make -n` rather than executed.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import unittest
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("verify_install", ROOT / "scripts" / "verify_install.py")
verify_install = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(verify_install)          # module-level code is import-safe


@dataclass
class Info:
    """Stands in for gamebuilder.caps.CapInfo — same attribute surface the audit reads."""

    present: bool = False
    version: str = ""
    path: str = ""
    install: str = ""
    note: str = ""


class FakeCaps:
    def __init__(self, present=(), versions=None, installs=None, notes=None):
        self.present = set(present)
        self.versions = versions or {}
        self.installs = installs or {}
        self.notes = notes or {}

    def get(self, name):
        return Info(present=name in self.present, version=self.versions.get(name, ""),
                    path=f"/usr/bin/{name}" if name in self.present else "",
                    install=self.installs.get(name, ""), note=self.notes.get(name, ""))


ALL = ("godot", "git-lfs", "xvfb", "sculta", "godot-templates", "asset-library", "inference")


def audit(caps, **kw):
    return verify_install.audit_toolchain(caps=caps, **kw)


class ToolchainAuditTests(unittest.TestCase):
    def test_everything_present_is_green_and_reports_versions(self):
        caps = FakeCaps(ALL, versions={"godot": "4.7.2 (steady)", "sculta": "forma 0.4.6"})
        fails, warns, lines = audit(caps)
        self.assertEqual((fails, warns), ([], []))
        self.assertTrue(any("4.7.2" in l for l in lines), lines)      # by version, not "yes"

    def test_missing_engine_fails_and_names_the_command(self):
        """The real failure mode: a wheel that imports perfectly on a box that cannot build."""
        caps = FakeCaps(set(ALL) - {"godot"})
        fails, warns, lines = audit(caps)
        self.assertEqual(len(fails), 1, fails)
        self.assertIn("godot", fails[0])
        from gamebuilder import toolchain
        self.assertIn(f"{toolchain.INSTALL_DOOR} --only godot --apply", fails[0],
                      "the fix the audit prints must be the door that exists")
        self.assertIn("✗ godot", "\n".join(lines))
        self.assertEqual(warns, [], "a lone missing engine must not be drowned in notes")

    def test_recommended_lanes_are_notes_not_failures(self):
        caps = FakeCaps({"godot"})                       # sculta / git-lfs / xvfb / inference all absent
        fails, warns, _ = audit(caps)
        self.assertEqual(fails, [], "the asset lanes must not block an install")
        self.assertEqual(len(warns), 4, warns)
        for dep in ("sculta", "git-lfs", "xvfb", "inference"):
            self.assertTrue(any(dep in w for w in warns), dep)

    def test_engine_optional_downgrades_only_the_engine(self):
        caps = FakeCaps({"git-lfs", "xvfb", "sculta", "inference"})  # no godot, everything else present
        fails, warns, _ = audit(caps, engine_optional=True)
        self.assertEqual(fails, [])
        self.assertEqual(len(warns), 1)
        self.assertIn("godot", warns[0])

    def test_env_var_is_read_when_no_argument_is_passed(self):
        caps = FakeCaps(set(ALL) - {"godot"})
        saved = os.environ.get("GB_ENGINE_OPTIONAL")
        os.environ["GB_ENGINE_OPTIONAL"] = "1"
        try:
            fails, warns, _ = audit(caps)                # engine_optional=None -> read the env
            self.assertEqual(fails, [])
            self.assertTrue(warns)
        finally:
            if saved is None:
                os.environ.pop("GB_ENGINE_OPTIONAL", None)
            else:
                os.environ["GB_ENGINE_OPTIONAL"] = saved
        fails, _, _ = audit(caps)                        # and back to strict without it
        self.assertEqual(len(fails), 1)

    def test_probes_may_supply_their_own_fix(self):
        """`CapInfo.install` is the actionable string the tools already show the model; the
        audit must not invent a worse one."""
        caps = FakeCaps(set(ALL) - {"godot"}, installs={"godot": "GB_GODOT_BIN=/path/to/Godot"})
        fails, _, _ = audit(caps)
        self.assertIn("GB_GODOT_BIN=/path/to/Godot", fails[0])

    def test_optional_deps_stay_quiet_unless_they_have_a_real_caveat(self):
        """An optional lane is said when the probe has a caveat, and silent when it does not.

        The old case was Unity's "no official Linux arm64 Editor"; the lane is gone from the product,
        and what stays under test is the rule: absence is wallpaper, a caveat is news.
        """
        missing = set(ALL) - {"asset-library"}
        _f, w_silent, _l = audit(FakeCaps(missing))
        self.assertEqual(w_silent, [], "an absent optional dep with nothing to say stays silent")

        _f2, w_note, lines = audit(FakeCaps(
            missing, notes={"asset-library": "a network lane: absent offline, and the cached "
                                              "licence texts expire — not a failed install"}))
        self.assertEqual(len(w_note), 1, w_note)
        self.assertIn("network lane", w_note[0])
        self.assertIn("asset-library", "".join(lines))

    def test_a_broken_probe_is_reported_not_swallowed(self):
        class Boom:
            def get(self, name):
                raise RuntimeError("probe wedged")

        fails, warns, _ = audit(Boom())                  # absence is the safe answer
        self.assertTrue(any("godot" in f for f in fails), fails)


class MakefileBootstrapTests(unittest.TestCase):
    """`make -n` only: prove the bootstrap is chained, without downloading anything."""

    def _dry_run(self, *args) -> str:
        r = subprocess.run(["make", "-n", *args], cwd=str(ROOT), capture_output=True,
                           text=True, timeout=120,
                           env={**os.environ, "PATH": os.environ.get("PATH", "")})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def _recipes(self, out: str, needle: str) -> list[str]:
        """Recipe lines that *run* `needle`, as opposed to the echo lines that mention it."""
        return [ln.strip() for ln in out.splitlines()
                if needle in ln and not ln.strip().startswith("echo")]

    def test_install_chains_the_bootstrap_before_the_audit(self):
        out = self._dry_run("install")
        apply_recipes = self._recipes(out, "install --apply")
        self.assertTrue(apply_recipes, "install must run the toolchain bootstrap")
        self.assertTrue(any("--only" in r for r in apply_recipes),
                        "…for the requested deps (`--retries` sits between the two flags)")
        self.assertTrue(self._recipes(out, "install --only"),
                        "and it must print the plan before applying it")
        self.assertLess(out.index("install --apply"), out.index("verify_install.py"),
                        "audit after bootstrap, or it reports the old state")

    def test_skip_toolchain_keeps_the_offline_behaviour(self):
        out = self._dry_run("install", "SKIP_TOOLCHAIN=1")
        self.assertEqual(self._recipes(out, "install --apply"), [],
                         "nothing may be downloaded when the operator opted out")
        self.assertIn("GB_ENGINE_OPTIONAL=1", out, "the audit must not fail CI for a missing engine")

    def test_toolchain_list_is_overridable(self):
        import re
        out = self._dry_run("install", "TOOLCHAIN=godot")
        recipes = [re.sub(r"\s*\|\|\s*true\s*$", "", r).strip()
                   for r in self._recipes(out, "install --apply")]
        self.assertTrue(any(r.endswith("--only godot") for r in recipes), recipes)

    def test_help_documents_the_new_switches(self):
        out = self._dry_run("help")
        self.assertIn("SKIP_TOOLCHAIN", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class PackageListTests(unittest.TestCase):
    """`pyproject` ships an explicit package list, so an unlisted subpackage is simply absent.

    That is the shape of bug that passes CI on a checkout and breaks the installed wheel: the new
    `gamebuilder/host` lane imported fine here and would have raised `ModuleNotFoundError` for
    anyone who ran `make install`. The disk is the authority, so the disk is what gets compared.
    """

    def _on_disk(self) -> set[str]:
        out = {"gamebuilder"}
        for d in sorted((ROOT / "gamebuilder").iterdir()):
            if d.is_dir() and (d / "__init__.py").is_file():
                out.add(f"gamebuilder.{d.name}")
        return out

    def _declared(self) -> set[str]:
        try:
            import tomllib
        except ImportError:                                # pragma: no cover — 3.11+ is the floor
            self.skipTest("tomllib missing")
        raw = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        return set(raw["tool"]["setuptools"]["packages"])

    def test_every_subpackage_on_disk_is_declared_for_the_wheel(self):
        missing = self._on_disk() - self._declared()
        self.assertEqual(missing, set(),
                         f"{sorted(missing)} exist(s) in the tree but are not in [tool.setuptools] "
                         "packages — installed users get an ImportError the checkout never sees")

    def test_no_packaging_entry_points_at_a_directory_that_is_gone(self):
        stale = self._declared() - self._on_disk()
        self.assertEqual(stale, set(), f"{sorted(stale)} listed but not on disk")


class AuditListTests(unittest.TestCase):
    """`scripts/verify_install.py` is the last gate of `make install`, and it checked a *list*.

    The one-command cutover deleted `gamebuilder/ui/`, and the audit still demanded
    `gamebuilder.ui.repl` — every test in this file stayed green because none of them read the list
    against the tree. An audit that names a deleted module fails every install on a box where
    nothing is wrong, which is worse than no audit: it teaches the operator to ignore it.
    """

    def _script_text(self) -> str:
        return (ROOT / "scripts" / "verify_install.py").read_text(encoding="utf-8")

    def _need(self) -> list[str]:
        import ast
        tree = ast.parse(self._script_text())
        for node in tree.body:
            if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "NEED_MODULES":
                return [e.value for e in node.value.elts if isinstance(e, ast.Constant)]
        self.fail("verify_install.py no longer declares NEED_MODULES — the audit stopped checking")
        return []                                              # pragma: no cover

    def test_every_module_the_audit_demands_exists_in_the_tree(self):
        bad = []
        for dotted in self._need():
            rel = dotted.replace("gamebuilder.", "").replace("gamebuilder/", "")
            parts = dotted.split(".")
            mod = ROOT.joinpath(*parts).with_suffix(".py")
            pkg = ROOT.joinpath(*parts) / "__init__.py"
            if not (mod.is_file() or pkg.is_file()):
                bad.append(dotted)
        self.assertEqual(bad, [], f"the install audit demands modules that do not exist: {bad}")

    def test_the_one_command_lanes_are_demanded(self):
        # A wheel that shipped the loop without its session record, log or input lane installs a
        # `gamebuilder` nobody can resume, read or steer — and nothing else would notice.
        need = set(self._need())
        for dotted in ("gamebuilder.autodiscovery", "gamebuilder.core.runs", "gamebuilder.feed",
                       "gamebuilder.runlog", "gamebuilder.input_lane"):
            self.assertIn(dotted, need, f"{dotted} is not audited: an incomplete wheel would pass")

    def test_the_deleted_surfaces_stay_out_of_the_audit(self):
        text = self._script_text()
        for gone in ("gamebuilder.ui", "ui.repl", "ui.console", "ui.web"):
            self.assertNotIn(gone, text, f"{gone} is in the audit but the package was deleted")
