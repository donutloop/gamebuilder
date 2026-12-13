"""Asset lane: the sculta CLI's failure contract.

The asset role in the factory is the one most likely to *look* busy while producing nothing, so
these tests aim at refusals rather than happy paths:

* a watchdog refusal must reach the model as `kind=host-memory` naming the fix — it used to reach
  it as `tool-crash` with a traceback, because the runner raised a class the registry never caught;
* a missing binary must say how to install it, not raise FileNotFoundError;
* the engine's own honesty boundary — `--strict` refuses an approximate boolean with exit 3 and
  writes no output — must surface as a named refusal, never as a "successful" export;
* the guard polices `--allow-import-dir`: the lane runs `--no-fs`, and a pass that widens what a
  generation script may read is a human decision, not a default.

The one live subprocess is `tests/fakes/forma`, which mirrors the real v0.4.6 contract: a version
string, `eval --strict --no-fs --json --out` writing a real glTF GLB, and exit 3 with an
`ERR: SCULTA_BOOLEAN_APPROXIMATE` line when strict mode would have to approximate.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamebuilder.caps import CapInfo, Caps                              # noqa: E402
from gamebuilder.config import load_config                              # noqa: E402
from gamebuilder.safety.guard import Guard                              # noqa: E402
from gamebuilder.safety.sandbox import WorkspaceJail                    # noqa: E402
from gamebuilder.safety.watchdog import MemoryWatchdog                  # noqa: E402
from gamebuilder.tools import sculta_cli                                # noqa: E402
from gamebuilder.tools.base import ToolRegistry                         # noqa: E402

FAKES = ROOT / "tests" / "fakes"


def build(tmp: Path, sculta_bin: str = "", mem_gib: float | None = None):
    cfg = load_config(workspace=tmp)
    wd = MemoryWatchdog.from_cfg(cfg.host)
    if mem_gib is not None:                     # simulate a box at the floor without touching /proc
        wd.admission = lambda need, tier="normal": type(
            "V", (), {"allowed": False, "reason": f"MemAvailable would drop to {mem_gib} GiB, "
                                                  f"below the {cfg.host.critical_gib} GiB floor "
                                                  f"(requested {need} GiB)"})()
    caps = Caps(cfg, tmp)
    caps._cache["sculta"] = CapInfo(
        name="sculta", present=bool(sculta_bin), path=sculta_bin,
        version="forma 0.4.6" if sculta_bin else "",
        detail="" if sculta_bin else "no forma binary found",
        install="make toolchain", probed_at=time.time())
    jail = WorkspaceJail(tmp, cfg.safety.deny_write_globs)
    cli = sculta_cli.ScultaCLI(cfg, caps, jail, wd, Guard(allow_shell=True), journal=None)
    return cli


class ScultaRefusalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-asset-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_watchdog_refusal_is_a_decision_not_a_crash(self):
        """Regression: the runner raised a class outside `ToolError`, so the registry filed a
        guard decision as an internal crash — wrong kind, useless hint, broken fingerprint."""
        cli = build(self.tmp, sculta_bin=str(FAKES / "forma"), mem_gib=9.4)
        reg = ToolRegistry()
        reg.extend(sculta_cli.specs(cli))
        res = reg.call("sculta_generate", {"name": "crate", "preset": "crate", "out_dir": "assets"},
                       caps=None)
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "host-memory", res.kind)
        self.assertNotEqual(res.kind, "tool-crash")
        self.assertIn("MemAvailable", res.to_message())
        self.assertIn("shrink the batch", res.hint)
        self.assertTrue(res.fingerprint, "the breaker must be able to count this refusal")
        self.assertNotIn("traceback", res.meta)

    def test_the_same_refusal_twice_counts_as_one_fingerprint(self):
        cli = build(self.tmp, sculta_bin=str(FAKES / "forma"), mem_gib=9.4)
        reg = ToolRegistry()
        reg.extend(sculta_cli.specs(cli))
        fps = {reg.call("sculta_generate", {"name": f"crate{i}", "preset": "crate",
                                            "out_dir": "assets"}).fingerprint
               for i in range(2)}
        self.assertEqual(len(fps), 1)
        self.assertEqual(reg.failures_for(fps.pop()), 2)

    def test_a_missing_sculta_names_the_install_command(self):
        cli = build(self.tmp, sculta_bin="")
        reg = ToolRegistry()
        reg.extend(sculta_cli.specs(cli))
        res = reg.call("sculta_generate", {"name": "crate", "preset": "crate", "out_dir": "assets"})
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "unavailable")
        self.assertIn("make toolchain", res.hint)

    def test_the_guard_refuses_a_pass_that_would_widen_file_access(self):
        """The lane runs `--no-fs`; `--allow-import-dir` is the one door that would let a
        generation script read files off disk, and it is a human decision, not a default."""
        cli = build(self.tmp, sculta_bin=str(FAKES / "forma"))
        from gamebuilder.safety.sandbox import SafetyViolation
        with self.assertRaises(SafetyViolation):
            cli._run([str(FAKES / "forma"), "--allow-import-dir", "/etc", "eval", "x.forma"],
                     30.0, "stem")

    def test_an_unknown_preset_is_refused_with_the_vocabulary(self):
        cli = build(self.tmp, sculta_bin=str(FAKES / "forma"))
        reg = ToolRegistry()
        reg.extend(sculta_cli.specs(cli))
        res = reg.call("sculta_generate", {"name": "crate", "preset": "wat"})
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "bad-arguments")
        self.assertIn("crystal", res.hint)

    def test_a_format_the_engine_cannot_write_is_refused_by_name(self):
        cli = build(self.tmp, sculta_bin=str(FAKES / "forma"))
        reg = ToolRegistry()
        reg.extend(sculta_cli.specs(cli))
        res = reg.call("sculta_generate", {"name": "crate", "fmt": "fbx"})
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "bad-arguments")
        self.assertIn("fbx", res.error)

    def test_textured_needs_a_glb(self):
        cli = build(self.tmp, sculta_bin=str(FAKES / "forma"))
        res = cli.generate("crate", preset="crate", fmt="obj", textured=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "bad-arguments")


class ScultaHappyPathTests(unittest.TestCase):
    """The fake mirrors the real binary's contract, so these assert the lane's own behaviour:
    the file lands, the observation is believed through its bytes, provenance is recorded."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-asset-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_generate_writes_a_real_glb_and_believes_it_through_its_bytes(self):
        cli = build(self.tmp, sculta_bin=str(FAKES / "forma"))
        res = cli.generate("gem", preset="crystal", size=1.0, height=1.5, bevel=0.05, seed=7)
        self.assertTrue(res.ok, res.error or res.content)
        out = self.tmp / "Assets" / "Generated" / "gem.glb"
        self.assertTrue(out.is_file())
        self.assertEqual(out.read_bytes()[:4], b"glTF", "magic bytes, not the extension")
        self.assertGreater(res.data["tris"], 0)
        self.assertEqual(res.data["preset"], "crystal")
        self.assertEqual(res.data["seed"], 7)

    def test_a_strict_refusal_is_a_named_refusal_not_a_success(self):
        os.environ["GB_FAKE_SCULTA_APPROX"] = "1"
        try:
            cli = build(self.tmp, sculta_bin=str(FAKES / "forma"))
            res = cli.generate("bad", preset="cube")
        finally:
            os.environ.pop("GB_FAKE_SCULTA_APPROX", None)
        self.assertFalse(res.ok)
        self.assertIn("SCULTA_BOOLEAN_APPROXIMATE", res.error + res.content)
        self.assertFalse((self.tmp / "Assets" / "Generated" / "bad.glb").exists(),
                         "a refused export must not leave a file behind")

    def test_a_claimed_success_with_no_file_is_refused(self):
        os.environ["GB_FAKE_SCULTA_FAIL"] = "empty"
        try:
            cli = build(self.tmp, sculta_bin=str(FAKES / "forma"))
            res = cli.generate("ghost", preset="cube")
        finally:
            os.environ.pop("GB_FAKE_SCULTA_FAIL", None)
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "sculta-empty-output")

    def test_a_file_that_is_not_a_glb_is_refused_despite_its_name(self):
        os.environ["GB_FAKE_SCULTA_FAIL"] = "notgltf"
        try:
            cli = build(self.tmp, sculta_bin=str(FAKES / "forma"))
            res = cli.generate("liar", preset="cube")
        finally:
            os.environ.pop("GB_FAKE_SCULTA_FAIL", None)
        self.assertFalse(res.ok)
        self.assertEqual(res.kind, "sculta-empty-output")
        self.assertIn("magic bytes", res.error)

    def test_the_triangle_budget_buys_a_decimate_rerun(self):
        cli = build(self.tmp, sculta_bin=str(FAKES / "forma"))
        res = cli.generate("big", preset="sphere", segments=64, tris_budget=50)
        self.assertTrue(res.ok, res.error or res.content)
        self.assertIn("decimated", res.content)
        self.assertLessEqual(res.data["tris"], 120)   # the fake decimates to a fixed smaller mesh

    def test_batch_reports_per_item_outcomes(self):
        cli = build(self.tmp, sculta_bin=str(FAKES / "forma"))
        res = cli.generate_many([{"name": "a", "preset": "cube"}, {"name": "b", "preset": "coin"}])
        self.assertTrue(res.ok, res.error or res.content)
        self.assertEqual(res.data["ok"], 2)
        self.assertTrue((self.tmp / "Assets" / "Generated" / "a.glb").is_file())
        self.assertTrue((self.tmp / "Assets" / "Generated" / "b.glb").is_file())

    def test_batch_carries_the_format_spelling_onto_fmt_instead_of_refusing_it(self):
        """The batch item schema used to advertise `format`, but `generate()` takes `fmt`.

        The model followed the schema, `generate(**params)` raised TypeError on a key the schema
        itself advertised, and the batch died with "unexpected keyword argument 'format'" (measured
        on snake_13122026, twice in one session). The schema now says `fmt` — the spelling the single
        tool and the handler both use — and the handler carries `format` across, so an older habit is
        not refused. Without the carry this raises TypeError rather than returning a result.
        """
        cli = build(self.tmp, sculta_bin=str(FAKES / "forma"))
        res = cli.generate_many([{"name": "a", "preset": "cube", "format": "glb"},
                                 {"name": "b", "preset": "coin", "fmt": "glb"}])
        self.assertTrue(res.ok, res.error or res.content)
        self.assertEqual(res.data["ok"], 2)
        self.assertTrue((self.tmp / "Assets" / "Generated" / "a.glb").is_file())
        self.assertTrue((self.tmp / "Assets" / "Generated" / "b.glb").is_file())

    def test_inspect_reads_the_magic_bytes_not_the_extension(self):
        cli = build(self.tmp, sculta_bin=str(FAKES / "forma"))
        cli.generate("gem", preset="crystal")
        res = cli.inspect("Assets/Generated/gem.glb")
        self.assertTrue(res.ok)
        self.assertEqual(res.data["kind"], "glb")
        self.assertEqual(res.data["record"]["seed"], 1337)


if __name__ == "__main__":
    unittest.main(verbosity=2)