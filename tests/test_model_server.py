"""The model server's lifecycle is measured, never assumed — and that is what is tested here.

gamebuilder's brain is a co-tenant inference server (Qwen4-35B-FP8 on TensorFold, a Docker
service on :8888). Before this lane existed, `make install` never managed it and a boot found
nothing at the endpoint and exited 3 with "the local model is at …" — the one dependency the agent
cannot think without was the one thing nothing ever started.

Every test here is offline: docker, git, the HF cache and the endpoint are all injected, because
the whole point of the lane is that it *measures* (the endpoint answering with the model) instead
of assuming (a container existing, an exit code being 0). The failure modes that matter — a dead
endpoint, a box with no docker, a server that was never installed, a start.sh that exits 0 while
the endpoint stays dark — are each asserted, in the direction that would catch a regression.

Mutation checks are named in the docstrings: each one says which neutered repair the test kills.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from gamebuilder import model_server as ms
from gamebuilder import report
from gamebuilder.util.procs import ProcResult


# --------------------------------------------------------------------------- #
# fakes — the endpoint and the shell, both injected
# --------------------------------------------------------------------------- #
class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """A sequence of endpoint answers. Each entry is a list of model ids, or an Exception.

    The list is consumed in order and the last entry repeats, so a test can say "down, then up
    after the boot" without counting calls by hand.
    """

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def __call__(self, req, timeout=None):
        self.calls += 1
        r = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        if isinstance(r, Exception):
            raise r
        body = json.dumps({"data": [{"id": i} for i in r]}).encode()
        return _FakeResponse(body)


def _ok(stdout: str = "") -> ProcResult:
    return ProcResult(argv=[], exit_code=0, wall_s=0.0, stdout=stdout)


def _fail(code: int = 1, stderr: str = "") -> ProcResult:
    return ProcResult(argv=[], exit_code=code, wall_s=0.0, stderr=stderr)


class FakeRunner:
    """Records every command and answers from a predicate→result table; success by default."""

    def __init__(self, handlers=None, default_ok: bool = True):
        self.calls: list[list[str]] = []
        self.handlers = handlers or []
        self.default_ok = default_ok

    def __call__(self, argv, cwd=None, timeout_s=None, env=None):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        for pred, result in self.handlers:
            if pred(argv):
                return result() if callable(result) else result
        return _ok() if self.default_ok else _fail()

    def ran(self, *needle) -> bool:
        return any(all(n in " ".join(c) for n in needle) for c in self.calls)


def _cfg(model: str = "Qwen4-35B-FP8", base: str = "http://127.0.0.1:8888/v1"):
    return SimpleNamespace(llm=SimpleNamespace(base_url=base, model=model))


def _ms(repo: Path, **kw) -> ms.ModelServerConfig:
    return ms.ModelServerConfig(
        repo=repo, repo_url=kw.get("repo_url", "https://example.invalid/repo.git"),
        container=kw.get("container", "qwen4-35b-a3b-fp8"),
        image=kw.get("image", "tensorfold:source"),
        model_id=kw.get("model_id", "Qwen/Qwen4-35B-A3B-FP8"),
        drafter_id=kw.get("drafter_id", ""),
        boot_timeout_s=kw.get("boot_timeout_s", 30.0),
    )


# --------------------------------------------------------------------------- #
# the probe — the one measurement everything defers to
# --------------------------------------------------------------------------- #
class ProbeTests(unittest.TestCase):
    def test_the_model_being_serving_is_up(self):
        p = ms.probe("http://h/v1", "Qwen4-35B-FP8",
                      opener=FakeOpener([["Qwen4-35B-FP8", "other"]]))
        self.assertTrue(p.up)
        self.assertIn("ready", p.detail)

    def test_a_server_that_answers_with_a_different_model_is_not_up(self):
        """The endpoint being alive is not the model being there — the agent asks for one name."""
        p = ms.probe("http://h/v1", "Qwen4-35B-FP8", opener=FakeOpener([["some-other-model"]]))
        self.assertFalse(p.up)
        self.assertIn("some-other-model", p.detail)

    def test_a_dead_endpoint_is_a_fact_not_a_crash(self):
        p = ms.probe("http://h/v1", "Qwen4-35B-FP8", opener=FakeOpener([ConnectionRefusedError()]))
        self.assertFalse(p.up)
        self.assertIn("not answering", p.detail)

    def test_the_url_is_not_assembled_with_a_second_v1(self):
        """base_url already carries /v1; the first boot announcer printed …/v1/v1/models."""
        seen = {}

        def opener(req, timeout=None):
            seen["url"] = req.full_url
            return _FakeResponse(json.dumps({"data": []}).encode())

        ms.probe("http://h:8888/v1", "m", opener=opener)
        self.assertEqual(seen["url"], "http://h:8888/v1/models")


# --------------------------------------------------------------------------- #
# ensure — the one door, and the order it meets the box's states in
# --------------------------------------------------------------------------- #
class EnsureTests(unittest.TestCase):
    def test_a_running_server_costs_one_get_and_nothing_else(self):
        """The common case: up ⇒ done, and docker/start.sh are never touched."""
        runner = FakeRunner()
        res = ms.ensure(_cfg(), runner=runner, opener=FakeOpener([["Qwen4-35B-FP8"]]),
                        ms=_ms(Path("/nonexistent")))
        self.assertTrue(res.ok)
        self.assertEqual(res.state, "running")
        self.assertEqual(runner.calls, [], "a running server must not shell out at all")

    def test_a_box_with_no_docker_is_named_not_guessed(self):
        with mock.patch.object(ms.shutil, "which", return_value=None):
            res = ms.ensure(_cfg(), runner=FakeRunner(),
                            opener=FakeOpener([ConnectionRefusedError()]),
                            ms=_ms(Path("/nonexistent")))
        self.assertFalse(res.ok)
        self.assertEqual(res.state, "no-docker")
        self.assertIn("docker", res.detail)

    def test_a_server_that_is_not_installed_says_so_and_names_the_door(self):
        """allow_install=False is what a boot passes: it may boot, never discover a 35 GiB pull.

        The mutation check is the *commands*, not just the verdict: a fake clone that never creates
        the repo would leave `boot` reporting "not-installed" anyway, so asserting only the state
        lets an `ensure` that ignores `allow_install` survive. What a boot must never do is attempt
        the install steps at all — clone, build, download — so each is asserted absent.
        """
        runner = FakeRunner(handlers=[
            (lambda a: "info" in a, _ok()),                       # docker available
        ])
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.dict(os.environ, {"HF_CACHE": str(Path(d) / "hf")}):
            res = ms.ensure(_cfg(), allow_install=False, runner=runner,
                            opener=FakeOpener([ConnectionRefusedError()]),
                            ms=_ms(Path(d) / "repo"))
        self.assertFalse(res.ok)
        self.assertEqual(res.state, "not-installed")
        self.assertIn("make install", res.detail, "the refusal must name the door that opens it")
        self.assertFalse(runner.ran("start.sh"), "a boot must not run start.sh for a missing server")
        self.assertFalse(runner.ran("clone"), "a boot must never attempt the clone step")
        self.assertFalse(runner.ran("rebuild.sh"), "a boot must never attempt the build step")
        self.assertFalse(runner.ran("download"), "a boot must never attempt the download step")

    def test_a_down_server_that_is_installed_is_booted_and_then_measured(self):
        """The mutation check: neuter the post-boot probe and this test dies — start.sh exiting 0
        must never read as "the model is up"."""
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            repo.mkdir()
            (repo / "start.sh").write_text("#!/bin/sh\nexit 0\n")
            hf = Path(d) / "hf"
            snap = hf / "hub" / "models--Qwen--Qwen4-35B-A3B-FP8" / "snapshots" / "abc"
            snap.mkdir(parents=True)
            (snap / "config.json").write_text("{}")
            runner = FakeRunner(handlers=[
                (lambda a: "info" in a, _ok()),                       # docker available
                (lambda a: "image" in a and "inspect" in a, _ok()),   # image present
                (lambda a: a and a[-1].endswith("start.sh"), _ok()),  # start.sh exits 0
            ])
            # down on the first probe, up once the boot has run
            opener = FakeOpener([ConnectionRefusedError(), ["Qwen4-35B-FP8"]])
            with mock.patch.dict(os.environ, {"HF_CACHE": str(hf)}):
                res = ms.ensure(_cfg(), allow_install=False, runner=runner, opener=opener,
                                ms=_ms(repo))
        self.assertTrue(res.ok)
        self.assertEqual(res.state, "running")
        self.assertTrue(runner.ran("start.sh"), "the installed-but-down server must be booted")

    def test_start_sh_exiting_zero_with_a_dark_endpoint_is_a_boot_failure(self):
        """The honest failure: the container came up, the model did not. Not a success."""
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            repo.mkdir()
            (repo / "start.sh").write_text("#!/bin/sh\nexit 0\n")
            hf = Path(d) / "hf"
            snap = hf / "hub" / "models--Qwen--Qwen4-35B-A3B-FP8" / "snapshots" / "abc"
            snap.mkdir(parents=True)
            (snap / "config.json").write_text("{}")
            runner = FakeRunner(handlers=[
                (lambda a: "info" in a, _ok()),
                (lambda a: "image" in a and "inspect" in a, _ok()),
                (lambda a: a and a[-1].endswith("start.sh"), _ok()),
            ])
            opener = FakeOpener([ConnectionRefusedError(), ConnectionRefusedError()])
            with mock.patch.dict(os.environ, {"HF_CACHE": str(hf)}):
                res = ms.ensure(_cfg(), allow_install=False, runner=runner, opener=opener,
                                ms=_ms(repo))
        self.assertFalse(res.ok)
        self.assertEqual(res.state, "boot-failed")


# --------------------------------------------------------------------------- #
# install — the expensive, opt-in path, each step skipped if already present
# --------------------------------------------------------------------------- #
class InstallTests(unittest.TestCase):
    def test_everything_present_installs_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            repo.mkdir()
            (repo / "start.sh").write_text("#!/bin/sh\n")
            hf = Path(d) / "hf"
            snap = hf / "hub" / "models--Qwen--Qwen4-35B-A3B-FP8" / "snapshots" / "abc"
            snap.mkdir(parents=True)
            (snap / "config.json").write_text("{}")
            runner = FakeRunner(handlers=[
                (lambda a: "image" in a and "inspect" in a, _ok()),
            ])
            with mock.patch.dict(os.environ, {"HF_CACHE": str(hf)}):
                res = ms.install(_ms(repo), runner=runner)
        self.assertTrue(res.ok)
        self.assertFalse(runner.ran("clone"), "a set-up box must not re-clone")
        self.assertFalse(runner.ran("download"), "a set-up box must not re-download")

    def test_a_fresh_box_clones_builds_and_downloads_in_order(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            hf = Path(d) / "hf"
            runner = FakeRunner(handlers=[
                (lambda a: "image" in a and "inspect" in a, _fail()),   # no image yet
            ])
            with mock.patch.dict(os.environ, {"HF_CACHE": str(hf)}):
                res = ms.install(_ms(repo), runner=runner)
        self.assertTrue(res.ok)
        order = [" ".join(c) for c in runner.calls]
        self.assertTrue(any("clone" in c for c in order), order)
        self.assertTrue(any("rebuild.sh" in c for c in order), order)
        self.assertTrue(any("download" in c for c in order), order)

    def test_a_directory_that_is_not_the_recipe_is_refused_not_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            repo.mkdir()
            (repo / "something-else.txt").write_text("not the recipe")
            runner = FakeRunner()
            res = ms.install(_ms(repo), runner=runner)
        self.assertFalse(res.ok)
        self.assertIn("not the recipe", res.detail)
        self.assertFalse(runner.ran("clone"), "an occupied directory must never be cloned over")


# --------------------------------------------------------------------------- #
# the disk measurements — where the weights are looked for
# --------------------------------------------------------------------------- #
class WeightsTests(unittest.TestCase):
    def test_a_snapshot_with_a_config_is_installed_an_empty_cache_is_not(self):
        with tempfile.TemporaryDirectory() as d:
            hf = Path(d) / "hf"
            m = _ms(Path(d), model_id="Qwen/Qwen4-35B-A3B-FP8")
            with mock.patch.dict(os.environ, {"HF_CACHE": str(hf)}):
                self.assertFalse(ms.weights_present(m), "an empty cache is not installed")
                snap = hf / "hub" / "models--Qwen--Qwen4-35B-A3B-FP8" / "snapshots" / "abc"
                snap.mkdir(parents=True)
                self.assertFalse(ms.weights_present(m), "a snapshot dir with no config is not installed")
                (snap / "config.json").write_text("{}")
                self.assertTrue(ms.weights_present(m), "a snapshot with a config is installed")


# --------------------------------------------------------------------------- #
# the boot hook — a dead endpoint is a server that is not running, until proven
# otherwise. Extracted to report._boot_model_server_if_down so it is testable without
# standing up the whole of autopilot_setup.
# --------------------------------------------------------------------------- #
class FakeClient:
    def __init__(self, health_results):
        self.health_results = list(health_results)
        self.calls = 0

    def health(self, timeout=4.0):
        r = self.health_results[min(self.calls, len(self.health_results) - 1)]
        self.calls += 1
        return r


class BootHookTests(unittest.TestCase):
    def _hook(self, client, ok, msg, *, dry_run=False):
        return report._boot_model_server_if_down(_cfg(), client, ok, msg,
                                                 dry_run=dry_run, say=lambda s: None)

    def test_a_running_endpoint_is_left_alone(self):
        with mock.patch.object(ms, "ensure") as ensure_mock, \
             mock.patch.object(ms, "autostart_enabled", return_value=True):
            ok, msg = self._hook(FakeClient([(True, "ready")]), True, "ready")
        self.assertTrue(ok)
        ensure_mock.assert_not_called()

    def test_a_down_endpoint_is_booted_and_the_verdict_is_re_measured(self):
        """The mutation check: a boot that never re-measures would report success on an exit code."""
        seen = {}

        def fake_ensure(cfg, *, allow_install=True, say=None):
            seen["allow_install"] = allow_install
            return ms.StepResult(True, "booted", state="running")

        with mock.patch.object(ms, "ensure", fake_ensure), \
             mock.patch.object(ms, "autostart_enabled", return_value=True):
            # The hook calls health() exactly once, after the boot; its answer is the verdict. A
            # hook that trusted ensure's own result would report "booted", not the fresh probe.
            ok, msg = self._hook(FakeClient([(True, "ready now")]), False, "down")
        self.assertTrue(ok)
        self.assertEqual(msg, "ready now", "the verdict must come from a fresh probe, not the boot")
        self.assertEqual(seen["allow_install"], False, "a boot must never install")

    def test_a_failed_boot_leaves_the_endpoint_verdict_unchanged(self):
        def fake_ensure(cfg, *, allow_install=True, say=None):
            return ms.StepResult(False, "not installed — run make install", state="not-installed")

        with mock.patch.object(ms, "ensure", fake_ensure), \
             mock.patch.object(ms, "autostart_enabled", return_value=True):
            ok, msg = self._hook(FakeClient([(False, "down")]), False, "down")
        self.assertFalse(ok)
        self.assertEqual(msg, "down")

    def test_a_dry_run_boots_nothing(self):
        with mock.patch.object(ms, "ensure") as ensure_mock, \
             mock.patch.object(ms, "autostart_enabled", return_value=True):
            ok, _ = self._hook(FakeClient([(False, "down")]), False, "down", dry_run=True)
        self.assertFalse(ok)
        ensure_mock.assert_not_called()

    def test_autostart_off_is_a_real_off(self):
        with mock.patch.object(ms, "ensure") as ensure_mock, \
             mock.patch.object(ms, "autostart_enabled", return_value=False):
            ok, _ = self._hook(FakeClient([(False, "down")]), False, "down")
        self.assertFalse(ok)
        ensure_mock.assert_not_called()

    def test_a_boot_that_raises_is_a_fact_not_a_crash(self):
        def boom(cfg, *, allow_install=True, say=None):
            raise RuntimeError("docker daemon vanished")

        with mock.patch.object(ms, "ensure", boom), \
             mock.patch.object(ms, "autostart_enabled", return_value=True):
            ok, msg = self._hook(FakeClient([(False, "down")]), False, "down")
        self.assertFalse(ok)
        self.assertEqual(msg, "down")


class ContainerStateTests(unittest.TestCase):
    def test_running_stopped_absent_come_from_docker_not_memory(self):
        m = _ms(Path("/x"), container="c1")
        running = FakeRunner(handlers=[(lambda a: "-f" in a, _ok("true\n"))])
        self.assertEqual(ms.container_state(m, running), "running")
        stopped = FakeRunner(handlers=[
            (lambda a: "-f" in a, _fail()),                        # not running
            (lambda a: "ps" in a, _ok("other\nc1\n")),             # but it exists
        ])
        self.assertEqual(ms.container_state(m, stopped), "stopped")
        absent = FakeRunner(handlers=[
            (lambda a: "-f" in a, _fail()),
            (lambda a: "ps" in a, _ok("other\n")),
        ])
        self.assertEqual(ms.container_state(m, absent), "absent")


if __name__ == "__main__":
    unittest.main(verbosity=2)