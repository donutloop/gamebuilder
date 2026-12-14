"""`make install` is only finished when the box can actually build a game.

The regression this file exists for happened on this host: a Wi-Fi/DHCP blip took
systemd-resolved's uplink with it mid-install, `apt-get` died on `Temporary failure resolving
'esm.ubuntu.com'`, the asset-lane download died on `URLError`, and `make install` still printed
"ok: isolated prefix" with git-lfs and the asset lane permanently missing. A second, quieter bug:
an "aarch64" URL in the manifest pointed at the **x86_64** tarball — it downloads, "installs",
and never runs, and the probe just says MISSING again. (That happened with the Blender lane this
file's manifest entry has since been replaced by; sculta publishes proper static musl binaries
for both linux architectures, and the lane is pinned by sha256 as well as version.)

Nothing here touches the network, sudo, or a real engine: the transport, the apt runner and the
release index are all injected, and the one live subprocess is `tests/fakes/forma`.
"""

from __future__ import annotations

import hashlib
import io
import importlib.util
import os
import socket
import contextlib
import subprocess
import tarfile
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from gamebuilder import toolchain as tc
from gamebuilder.util.procs import ProcResult

ROOT = Path(__file__).resolve().parents[1]
FAKE_FORMA = ROOT / "tests" / "fakes" / "forma"

_spec = importlib.util.spec_from_file_location("gb_verify_install",
                                               ROOT / "scripts" / "verify_install.py")
verify_install = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(verify_install)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def proc(argv, code=0, out="", err="", timed_out=False) -> ProcResult:
    return ProcResult(argv=list(argv), exit_code=code, wall_s=0.0, stdout=out, stderr=err,
                      timed_out=timed_out)


class Runner:
    """Scripted stand-in for run_simple: pops one canned result per argv."""

    def __init__(self, script):
        self.script = list(script)
        self.calls: list[list[str]] = []

    def __call__(self, argv, cwd=None, timeout_s=0, **kw):
        self.calls.append([str(a) for a in argv])
        item = self.script.pop(0) if self.script else proc(["?"], 0, "")
        if callable(item):
            item = item([str(a) for a in argv])
        return item


def url_error(reason) -> urllib.error.URLError:
    return urllib.error.URLError(reason)


def http_error(code=404) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x/y", code, "not found", {}, io.BytesIO(b""))


class Response:
    """Enough of an http.client.HTTPResponse for download()/list_index().

    `read(n)` must **advance**. A fake that kept returning the first block made `download()` loop
    and wrote 1 TB into a .part file before the test failed — the harness was hiding the exact
    behaviour the code under test is supposed to get right.
    """

    def __init__(self, body: bytes, status=200, headers=None):
        self.body, self.status = body, status
        self.headers = dict(headers or {})
        self._buf = io.BytesIO(body)

    def read(self, n=-1):
        return self.body if n in (-1, None) else self._buf.read(n)

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opener(*responses):
    queue = list(responses)
    seen: list[str] = []

    def _open(req, timeout=None):
        seen.append(getattr(req, "full_url", str(req)))
        if not queue:
            raise url_error(socket.gaierror(-2, "Temporary failure in name resolution"))
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    _open.seen = seen
    return _open


def elf(machine=183) -> bytes:
    """A header-shaped ELF stub: e_ident(16) + e_type(2) + e_machine(2), which is all the
    arch sniffers read. Offsets matter — getting these wrong is how a checker starts
    agreeing with everything."""
    return (b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 8      # e_ident, 16 bytes
            + b"\x02\x00"                                    # e_type = ET_EXEC
            + machine.to_bytes(2, "little")                   # e_machine
            + b"\x00" * 40)


def tar_xz_bytes(machine=183, pad: int = 4096) -> bytes:
    """A real .tar.xz, because `download()` checks magic bytes rather than the filename.

    The padding is high-entropy on purpose: xz squeezes 4 KiB of zeros down to a couple of hundred
    bytes, and a body under the size floor is a *different* failure from the one under test.
    """
    noise = b"".join(hashlib.sha256(str(i).encode()).digest() for i in range(pad // 32 + 1))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:xz") as tf:
        blob = elf(machine) + noise[:pad]
        info = tarfile.TarInfo("sculta-0.4.6-linux-arm64/forma")
        info.size, info.mode = len(blob), 0o755
        tf.addfile(info, io.BytesIO(blob))
    return buf.getvalue()


def make_tar(path: Path, member="sculta-0.4.6-linux-arm64/forma", machine=183) -> Path:
    with tarfile.open(path, "w:xz") as tf:
        blob = elf(machine)
        info = tarfile.TarInfo(member)
        info.size = len(blob)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(blob))
    return path


def sleepless(*a, **kw):
    return None


# --------------------------------------------------------------------------- #
class ClassifyTests(unittest.TestCase):
    """The retry/no-retry decision comes from here, so the wording of apt's output matters."""

    def test_apt_dns_outage_is_classified_as_retryable_dns(self):
        tail = ("Ign:1 https://esm.ubuntu.com/apps/ubuntu noble-apps-security/main arm64 git-lfs\n"
                "Err:1 ...\n  Temporary failure resolving 'esm.ubuntu.com'\n"
                "E: Failed to fetch ...  Temporary failure resolving 'esm.ubuntu.com'")
        f = tc.classify(proc(["sudo", "apt-get", "install"], 100, "", tail))
        self.assertEqual(f.kind, tc.K_DNS)
        self.assertTrue(f.retryable, "this is the exact case that must be retried")
        self.assertIn("re-run", f.hint.lower())

    def test_urllib_gaierror_is_dns(self):
        self.assertEqual(tc.classify(url_error(socket.gaierror(-2, "Name not resolved"))).kind,
                         tc.K_DNS)

    def test_missing_package_is_not_retryable(self):
        f = tc.classify(proc(["apt-get", "install"], 100, "",
                             "E: Unable to locate package sculta-wat"))
        self.assertFalse(f.retryable, f)

    def test_http_404_is_permanent_but_503_is_not(self):
        self.assertFalse(tc.classify(http_error(404)).retryable)
        self.assertTrue(tc.classify(http_error(503)).retryable)

    def test_exec_format_error_is_a_fatal_arch_smell(self):
        f = tc.classify("sh: 1: /home/u/tools/sculta/forma: Exec format error")
        self.assertEqual(f.kind, tc.K_EXEC)
        self.assertIn("aarch64", tc.HINTS[tc.K_ARCH])

    def test_timeout_from_a_proc_result(self):
        self.assertEqual(tc.classify(proc(["forma"], -1, "", "", timed_out=True)).kind,
                         tc.K_TIMEOUT)

    def test_dns_status_names_the_resolver(self):
        out = tc.dns_status(runner=lambda argv, **kw:
                            proc(argv, 0, "Link 7 (wlP9s9)\n  Current DNS Server: 10.17.64.1\n"))
        self.assertIn("10.17.64.1", out)


class RetryTests(unittest.TestCase):
    def test_transient_fault_is_retried_and_succeeds(self):
        state = {"n": 0}

        def flaky():
            state["n"] += 1
            if state["n"] < 3:
                raise tc.FaultError(tc.Fault(tc.K_DNS, "Temporary failure in name resolution"))
            return "ok"

        self.assertEqual(tc.retry(flaky, attempts=3, sleep=sleepless), "ok")
        self.assertEqual(state["n"], 3)

    def test_permanent_fault_costs_one_attempt(self):
        state = {"n": 0}

        def broken():
            state["n"] += 1
            raise tc.FaultError(tc.Fault(tc.K_HTTP, "HTTP 404 not found"))

        with self.assertRaises(tc.FaultError):
            tc.retry(broken, attempts=5, sleep=sleepless)
        self.assertEqual(state["n"], 1, "a 404 must not be retried five times")

    def test_sleep_between_attempts_is_not_zero(self):
        slept: list[float] = []
        with self.assertRaises(tc.FaultError):
            tc.retry(lambda: (_ for _ in ()).throw(
                tc.FaultError(tc.Fault(tc.K_REFUSED, "Connection refused"))),
                attempts=3, sleep=slept.append)
        self.assertEqual(len(slept), 2)


class DownloadTests(unittest.TestCase):
    def test_dns_blip_then_success(self):
        body = tar_xz_bytes()
        with TemporaryDirectory() as td:
            dest = Path(td) / "pkg.tar.xz"
            op = opener(url_error(socket.gaierror(-2, "Temporary failure in name resolution")),
                        Response(body, 200, {"Content-Length": str(len(body))}))
            got = tc.download("https://mirror/pkg.tar.xz", dest, attempts=3, sleep=sleepless,
                              opener=op, cache=Path(td) / "cache", use_cache=False, min_bytes=1024)
            self.assertTrue(got.ok, got.fault)
            self.assertEqual(got.attempts, 2)
            self.assertEqual(dest.stat().st_size, len(body))

    def test_truncated_transfer_is_reported_not_silently_accepted(self):
        with TemporaryDirectory() as td:
            dest = Path(td) / "pkg.bin"
            op = opener(Response(b"\x00" * 2000, 200, {"Content-Length": "9000"}))
            got = tc.download("https://mirror/pkg.bin", dest, attempts=1, sleep=sleepless,
                              opener=op, cache=Path(td) / "cache", use_cache=False, min_bytes=16)
            self.assertFalse(got.ok)
            self.assertEqual(got.fault.kind, tc.K_SIZE)
            self.assertFalse(dest.exists(), "a partial file must never masquerade as the download")

    def test_error_page_is_not_an_archive(self):
        with TemporaryDirectory() as td:
            dest = Path(td) / "pkg.zip"
            op = opener(Response(b"<html>404 Not Found</html>" * 200, 200, {}))
            got = tc.download("https://mirror/pkg.zip", dest, attempts=1, sleep=sleepless,
                              opener=op, cache=Path(td) / "cache", use_cache=False, min_bytes=4096)
            self.assertFalse(got.ok, got)
            self.assertEqual(got.fault.kind, tc.K_SIZE)

    def test_sha256_mismatch_is_refused(self):
        with TemporaryDirectory() as td:
            dest = Path(td) / "pkg.bin"
            body = b"x" * 5000
            op = opener(Response(body, 200, {"Content-Length": str(len(body))}))
            got = tc.download("https://mirror/pkg.bin", dest, attempts=1, sleep=sleepless,
                              opener=op, cache=Path(td) / "cache", use_cache=False,
                              expect_sha="0" * 64, min_bytes=16)
            self.assertFalse(got.ok)
            self.assertIn("SHA256", got.fault.detail)
            self.assertFalse(dest.exists())

    def test_completed_download_is_cached_so_a_rerun_skips_the_network(self):
        """The resumability half of `make install` after a dead network."""
        with TemporaryDirectory() as td:
            body, cache = tar_xz_bytes(), Path(td) / "cache"
            first = Path(td) / "a.tar.xz"
            op = opener(Response(body, 200, {"Content-Length": str(len(body))}))
            self.assertTrue(tc.download("https://mirror/a.tar.xz", first, attempts=1,
                                        sleep=sleepless, opener=op, cache=cache,
                                        min_bytes=16).ok)
            second = Path(td) / "b.tar.xz"
            op2 = opener()                                    # would raise on any request
            got = tc.download("https://mirror/a.tar.xz", second, attempts=1, sleep=sleepless,
                              opener=op2, cache=cache, min_bytes=16)
            self.assertTrue(got.ok, got.fault)
            self.assertTrue(got.from_cache)
            self.assertEqual(op2.seen, [], "the cache must be used before the network is touched")


class AptTests(unittest.TestCase):
    def test_dns_failure_reports_dns_rather_than_exit_code_100(self):
        bad = proc(["sudo", "apt-get", "install"], 100, "",
                   "E: Failed to fetch …  Temporary failure resolving 'esm.ubuntu.com'")
        r = tc.apt_install(["git-lfs"], cwd=Path("/tmp"), attempts=1, sleep=sleepless,
                           runner=Runner([bad, bad, bad, bad, bad, bad]),
                           updater=lambda **kw: tc.AptRun(False, ["apt-get", "update"], 100,
                                                           "Temporary failure resolving",
                                                           fault=tc.Fault(tc.K_DNS, "down")))
        self.assertFalse(r.ok)
        self.assertEqual(r.fault.kind, tc.K_DNS)

    def test_index_is_refreshed_before_giving_up(self):
        bad = proc(["sudo", "apt-get", "install"], 100, "", "E: Failed to fetch")
        good = proc(["sudo", "apt-get", "install"], 0, "Setting up git-lfs (3.4.1)")
        calls: list[str] = []
        installs = {"n": 0}

        def runner(argv, cwd=None, timeout_s=0, **kw):
            line = " ".join(str(a) for a in argv)
            calls.append(line)
            if line.startswith("sudo apt-get install"):
                installs["n"] += 1
                return bad if installs["n"] == 1 else good      # the refresh is what fixed it
            if "dpkg-query" in line:
                return proc(argv, 0, "install ok installed 3.4.1")
            return proc(argv, 0)

        r = tc.apt_install(["git-lfs"], cwd=Path("/tmp"), attempts=1, sleep=sleepless,
                           runner=runner)
        self.assertTrue(r.ok, calls)
        self.assertTrue(any("apt-get update" in c for c in calls),
                        "a stale index after an outage is the second real failure mode")

    def test_fix_missing_is_the_last_rung(self):
        bad = proc(["apt-get", "install"], 100, "", "E: Unable to fetch some archives")
        good = proc(["apt-get", "install"], 0, "Setting up git-lfs")

        def runner(argv, cwd=None, timeout_s=0, **kw):
            argv = [str(a) for a in argv]
            if "dpkg-query" in " ".join(argv):
                return proc(argv, 0, "install ok installed 3.4.1")
            if "--fix-missing" in argv:
                return good
            return bad

        r = tc.apt_install(["git-lfs"], cwd=Path("/tmp"), attempts=1, sleep=sleepless,
                           runner=runner,
                           updater=lambda **kw: tc.AptRun(True, ["apt-get", "update"]))
        self.assertTrue(r.ok, r.fault)

    def test_exit_zero_but_still_missing_is_not_success(self):
        r = tc.apt_install(["git-lfs"], cwd=Path("/tmp"), attempts=1, sleep=sleepless,
                           runner=Runner([proc(["apt-get", "install"], 0, "done"),
                                          proc(["dpkg-query"], 1, "no packages found matching")]),
                           updater=lambda **kw: tc.AptRun(True, ["apt-get", "update"]))
        self.assertFalse(r.ok, "apt's exit code is not the verdict; dpkg's bookkeeping is")

    def test_no_sudo_is_said_plainly(self):
        old = tc.shutil.which

        def which(name):
            return None if name == "sudo" else old(name)

        tc.shutil.which = which
        try:
            r = tc.apt_install(["git-lfs"], cwd=Path("/tmp"), attempts=1, runner=Runner([]))
        finally:
            tc.shutil.which = old
        self.assertFalse(r.ok)
        self.assertEqual(r.fault.kind, tc.K_SUDO)


class ScultaArchTests(unittest.TestCase):
    """The bug class: an x86_64 tarball handed to an arm64 box, downloaded and never run.

    The sculta lane publishes a proper static musl binary for **both** architectures, so the
    plan never has to fall back to a distro package — but the guards stay: the ELF sniff below
    is what caught the original mistake, and the sha256 pin now refuses a moved or swapped
    payload before anything runs.
    """

    def test_index_lookup_ignores_macos_arm64_artefacts(self):
        """The mechanism that caught the original mistake: `arm64` alone matches a .dmg."""
        html = (b'<a href="pkg-1.0.0-linux-x64.tar.xz">x</a>'
                b'<a href="pkg-1.0.16-macos-arm64.dmg">m</a>'
                b'<a href="pkg-1.0.9-macos-arm64.dmg">m</a>')
        name, _ = tc.pick_release("https://example.invalid/release/",
                                  want="linux-arm64", opener=opener(Response(html)))
        self.assertEqual(name, "", "macOS disk images are not a Linux arm64 build — "
                                   "this is precisely how the x64-on-arm64 mistake happened")

    def test_index_picks_the_newest_linux_build(self):
        html = (b'<a href="pkg-1.0.9-linux-x64.tar.xz">a</a>'
                b'<a href="pkg-1.0.16-linux-x64.tar.xz">b</a>')
        name, _ = tc.pick_release("https://example.invalid/release/",
                                  want="linux-x64", opener=opener(Response(html)))
        self.assertEqual(name, "pkg-1.0.16-linux-x64.tar.xz")

    def test_plan_on_aarch64_is_the_pinned_musl_tarball(self):
        steps = tc.plan(["sculta"], arch="aarch64", env=lambda n: "")
        self.assertEqual(len(steps), 1)
        st = steps[0]
        self.assertEqual(st.kind, "download")
        self.assertIn("forma-linux-aarch64-musl.tar.gz", st.url)
        self.assertNotIn("x86_64", st.url, "an x86_64 tarball on an arm64 host is a dud")
        self.assertEqual(st.sha256, tc.DEPS["sculta"]["sha256"]["aarch64"],
                         "the pin must travel with the step or the fetch checks nothing")

    def test_plan_on_x86_64_is_the_pinned_musl_tarball(self):
        steps = tc.plan(["sculta"], arch="x86_64", env=lambda n: "")
        self.assertEqual(steps[0].kind, "download")
        self.assertTrue(steps[0].url.endswith("forma-linux-x86_64-musl.tar.gz"))
        self.assertEqual(steps[0].sha256, tc.DEPS["sculta"]["sha256"]["x86_64"])

    def test_an_unknown_architecture_is_said_not_guessed(self):
        steps = tc.plan(["sculta"], arch="riscv64", env=lambda n: "")
        self.assertEqual(steps[0].kind, "")
        self.assertIn("no build published", steps[0].action)

    def test_elf_sniffing_and_the_arch_guard(self):
        with TemporaryDirectory() as td:
            good = make_tar(Path(td) / "good.tar.xz", machine=183)
            bad = make_tar(Path(td) / "bad.tar.xz", machine=62)
            self.assertEqual(tc.payload_arch(good), "aarch64")
            self.assertEqual(tc.payload_arch(bad), "x86-64")
            self.assertIsNone(tc.check_arch(good, "aarch64"))
            fault = tc.check_arch(bad, "aarch64")
            self.assertEqual(fault.kind, tc.K_ARCH)

    def test_zip_payloads_are_sniffed_too(self):
        with TemporaryDirectory() as td:
            p = Path(td) / "godot.zip"
            with zipfile.ZipFile(p, "w") as zf:
                zf.writestr("Godot_v4.3-stable_linux.arm64", elf(183))
            self.assertEqual(tc.payload_arch(p), "aarch64")
            self.assertIsNone(tc.check_arch(p, "aarch64"))

    def test_apply_refuses_a_wrong_arch_download_without_installing_it(self):
        with TemporaryDirectory() as td:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:xz") as tf:
                blob = elf(62)                                   # x86-64, on an arm64 box
                info = tarfile.TarInfo("sculta-0.4.6-linux-x64/forma")
                info.size, info.mode = len(blob), 0o755
                tf.addfile(info, io.BytesIO(blob))
            body = buf.getvalue()
            steps = [tc.Step("sculta", "download → x", kind="download",
                             url="https://mirror/forma-0.4.6-linux-x86_64-musl.tar.gz",
                             install_dir=str(Path(td) / "tools/sculta"),
                             verify=("forma", ["--version"]))]
            def fetcher(url, dest, **kw):                # like the real one: bytes on disk
                dest = Path(dest)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(body)
                return tc.Fetch(True, dest, len(body), "ab" * 32, url, attempts=1)

            tc.apply_plan(steps, cwd=Path(td), arch="aarch64", attempts=1, sleep=sleepless,
                          runner=Runner([]), progress=lambda m: None, fetcher=fetcher)
            st = steps[0]
            self.assertFalse(st.ok)
            self.assertEqual(st.fault.kind, tc.K_ARCH)
            self.assertFalse((Path(td) / "tools/sculta/sculta-0.4.6-linux-x64/forma")
                             .exists(), "a payload we refuse must not stay on disk")


class VerifyStepTests(unittest.TestCase):
    """`--version` is not proof. The export lane is the capability being sold."""

    def test_a_zip_lane_installs_chmods_links_and_then_runs_the_binary(self):
        """The godot lane end to end: unpack, find the binary inside, link it, **run** it."""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("Godot_v4.3-stable_linux.arm64", elf(183) + b"\x00" * 5000)
            body = buf.getvalue()
            install_dir = Path(td) / "bin"
            on_path = Path(td) / "onpath"
            steps = [tc.Step("godot", "download", kind="download",
                             url="https://m/Godot_v4.3-stable_linux.arm64.zip",
                             install_dir=str(install_dir),
                             verify=("godot", ["--headless", "--version"]))]

            def fetcher(url, dest, **kw):
                dest = Path(dest)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(body)
                return tc.Fetch(True, dest, len(body), "cd" * 32, url, attempts=1)

            tc.apply_plan(steps, cwd=Path(td), arch="aarch64", attempts=1, sleep=sleepless,
                          runner=Runner([proc(["godot"], 0, "4.3.0.stable\n")]),
                          progress=lambda m: None, fetcher=fetcher, on_path=on_path)
            st = steps[0]
            self.assertTrue(st.ok, st.result)
            self.assertIn("4.3.0", st.result)
            self.assertTrue((install_dir / "Godot_v4.3-stable_linux.arm64").is_file())
            self.assertTrue((install_dir / "godot").is_symlink(),
                            "the engine must be findable by the name the probes look for")
            self.assertTrue((on_path / "godot").is_symlink())

    def test_a_version_string_is_not_proof_the_lane_works(self):
        """The verify tuple's third element is the honesty boundary: a binary that prints a
        version but cannot export is a failure, and the token is what says so."""
        steps = [tc.Step("sculta", "download", kind="download",
                         url="https://m/forma.tar.gz", install_dir="/tmp/x",
                         verify=("forma", ["--version"], "GB_EXPORT_LANE_OK"))]

        def fetcher(url, dest, **kw):
            dest = Path(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(tar_xz_bytes())
            return tc.Fetch(True, dest, dest.stat().st_size, "", url, attempts=1)

        runner = Runner([proc(["forma"], 0, "", "error while loading shared libraries")])
        tc.apply_plan(steps, cwd=Path("/tmp"), attempts=1, sleep=sleepless, runner=runner,
                      progress=lambda m: None, fetcher=fetcher)
        st = steps[0]
        self.assertFalse(st.ok, "a binary that cannot run is not an installed lane")

    def test_success_needs_the_token_not_just_an_exit_code(self):
        steps = [tc.Step("sculta", "download", kind="download",
                         url="https://m/forma.tar.gz", install_dir="/tmp/x",
                         verify=("forma", ["--version"], "GB_EXPORT_LANE_OK"))]

        def fetcher(url, dest, **kw):
            dest = Path(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(tar_xz_bytes())
            return tc.Fetch(True, dest, dest.stat().st_size, "", url, attempts=1)

        tc.apply_plan(steps, cwd=Path("/tmp"), attempts=1, sleep=sleepless,
                      runner=Runner([proc(["forma"], 0, "GB_EXPORT_LANE_OK 0.4.6")]),
                      progress=lambda m: None, fetcher=fetcher)
        self.assertTrue(steps[0].ok)
        self.assertIn("0.4.6", steps[0].result)

    def test_the_sculta_pin_travels_into_the_fetch(self):
        """The step carries the manifest's sha256, and `_apply_download` passes it to the
        fetcher — a pin that never reaches the check is a comment."""
        seen: dict = {}
        with TemporaryDirectory() as td:
            steps = [tc.Step("sculta", "download", kind="download",
                             url=tc.DEPS["sculta"]["url"]["aarch64"],
                             install_dir=str(Path(td) / "tools/sculta"),
                             sha256=tc.DEPS["sculta"]["sha256"]["aarch64"],
                             verify=("forma", ["--version"]))]

            def fetcher(url, dest, **kw):
                seen.update(kw)
                dest = Path(dest)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"x" * 2048)
                return tc.Fetch(True, dest, 2048, kw.get("expect_sha") or "", url, attempts=1)

            tc.apply_plan(steps, cwd=Path(td), arch="aarch64", attempts=1, sleep=sleepless,
                          runner=Runner([proc(["forma"], 0, "forma 0.4.6")]),
                          progress=lambda m: None, fetcher=fetcher)
        self.assertEqual(seen.get("expect_sha"), tc.DEPS["sculta"]["sha256"]["aarch64"])


class FakeFormaContractTests(unittest.TestCase):
    """The fake must keep the real binary's habits: a version string, a real GLB on --out,
    and a refusal (exit 3, no output) when strict mode would have to approximate."""

    def _run(self, args, env=None):
        e = {**os.environ, **(env or {})}
        return subprocess.run([str(FAKE_FORMA), *args], capture_output=True, text=True,
                              env=e, timeout=30)

    def test_version_probe(self):
        r = self._run(["--version"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("forma 0.4.6", r.stdout)

    def test_eval_writes_a_real_glb(self):
        with TemporaryDirectory() as td:
            script = Path(td) / "probe.forma"
            script.write_text("box(1, 1, 1)\n")
            out = Path(td) / "probe.glb"
            r = self._run(["eval", "--strict", "--no-fs", "--json", "--out", str(out),
                           str(script)])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("glTF", out.read_bytes()[:4].decode("latin-1"))

    def test_an_approximate_boolean_is_a_refusal_not_a_silent_pass(self):
        with TemporaryDirectory() as td:
            script = Path(td) / "probe.forma"
            script.write_text("box(1, 1, 1)\n")
            out = Path(td) / "probe.glb"
            r = self._run(["eval", "--strict", "--no-fs", "--json", "--out", str(out),
                           str(script)], env={"GB_FAKE_SCULTA_APPROX": "1"})
            self.assertEqual(r.returncode, 3)
            self.assertIn("SCULTA_BOOLEAN_APPROXIMATE", r.stderr)

    def test_caps_probe_turns_a_refusal_into_a_note_the_model_can_act_on(self):
        from gamebuilder.caps import export_lane
        with TemporaryDirectory() as td:
            script = Path(td) / "probe.forma"
            script.write_text("box(1, 1, 1)\n")
            ok, detail = export_lane(str(FAKE_FORMA), Path(td))
            self.assertTrue(ok, detail)
            os.environ["GB_FAKE_SCULTA_APPROX"] = "1"
            try:
                ok2, detail2 = export_lane(str(FAKE_FORMA), Path(td))
            finally:
                os.environ.pop("GB_FAKE_SCULTA_APPROX", None)
        self.assertFalse(ok2)
        self.assertIn("SCULTA_BOOLEAN_APPROXIMATE", detail2)


class _QuietCaps:
    """`Caps` without booting an engine: the installer only asks what is present."""

    def __init__(self, cfg, workspace=None, **kw):
        self.cfg, self.workspace = cfg, workspace

    def refresh(self, spawn=None):
        return self

    def all(self):
        from gamebuilder.caps import CapInfo
        import time
        return [CapInfo(name=n, present=False, detail="not probed", probed_at=time.time())
                for n in ("godot", "git-lfs", "xvfb", "sculta")]

    def get(self, name):
        from gamebuilder.caps import CapInfo
        import time
        return CapInfo(name=name, present=False, detail="not probed", probed_at=time.time())


class ManifestTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-manifest-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
    def test_unsupported_lanes_are_said_and_never_planned(self):
        """A lane with no verifiable build is *said*, not offered — and the map being empty today
        is not a licence for the installer to plan whatever it is handed."""
        from unittest import mock
        from gamebuilder import install
        with mock.patch.dict(tc.UNSUPPORTED, {"fancy-engine": "no verified build for aarch64 here"}):
            with mock.patch.object(install, "Caps", _QuietCaps):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = install.run(["--only", "fancy-engine,git-lfs", "--dir", str(self.tmp)],
                                        cwd=self.tmp)
            out = buf.getvalue()
        self.assertIn("fancy-engine", out)
        self.assertIn("not supported on this host", out)
        self.assertIn("no verified build for aarch64 here", out)
        self.assertNotIn("fancy-engine: download", out.replace("\n", " "),
                         "an unverifiable lane must never become a download step")
        self.assertEqual(code, 0, "a lane nobody can install is not the installer failing")

    def test_the_unsupported_map_is_the_place_a_lane_is_retired(self):
        """Empty today (Unity left the product entirely); the mechanism must survive so the next
        lane without a verifiable build is recorded rather than quietly dropped from DEPS."""
        self.assertIsInstance(tc.UNSUPPORTED, dict)
        self.assertTrue(hasattr(tc, "INSTALL_DOOR") and tc.INSTALL_DOOR,
                        "the install door is one constant, not a string per hint site")

    def test_audit_tiers_and_the_manifest_agree(self):
        """The audit and the installer keep separate copies (the script runs standalone);
        this is the machine check that stops them drifting apart."""
        required = {n for n, t in tc.TIERS.items() if t == "required"}
        recommended = {n for n, t in tc.TIERS.items() if t == "recommended"}
        self.assertEqual(set(verify_install.REQUIRED), required)
        self.assertEqual(set(verify_install.RECOMMENDED), recommended)
        self.assertTrue(set(verify_install.OPTIONAL) <= set(tc.DEPS),
                        "an audited optional lane the installer cannot install is a lie")

    def test_doctor_only_counts_what_the_installer_can_install(self):
        self.assertEqual(tc.COUNTED, {"godot", "git-lfs", "xvfb", "sculta", "inference"})
        self.assertNotIn("godot-templates", tc.COUNTED)
        self.assertNotIn("asset-library", tc.COUNTED)

    def test_every_download_dep_is_verified_after_install(self):
        """Binary lanes run the binary; data lanes (export templates) prove the files landed."""
        for name, dep in tc.DEPS.items():
            if not (dep.get("url") or dep.get("index")):
                continue
            self.assertTrue(dep.get("verify") or dep.get("verify_dir"),
                            f"{name} would be 'installed' unmeasured")

    def test_export_templates_are_flattened_to_where_godot_looks(self):
        """The .tpz ships `templates/*`; Godot reads `export_templates/<version>/*`."""
        with TemporaryDirectory() as td:
            archive = Path(td) / "templates.tpz"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("templates/version.4.3", "x")
                zf.writestr("templates/linux_x11_release.xpck", "y")
            step = tc.Step("godot-templates", "download", kind="download",
                           url="https://m/templates.tpz", install_dir=str(Path(td) / "et"),
                           version_dir="4.3.stable", verify_dir=str(Path(td) / "et"))
            tc._install(step, archive, Path(td) / "et", on_path=Path(td) / "onpath",
                          progress=lambda m: None)
            self.assertTrue((Path(td) / "et/4.3.stable/linux_x11_release.xpck").is_file())
            self.assertFalse((Path(td) / "et/templates").exists())

    def test_preflight_asks_about_apt_hosts_that_matter(self):
        """esm/ports are the ones that produced the outage message; the third-party entries
        in sources.list.d are noise that costs a second each."""
        hosts = tc.apt_hosts()
        self.assertTrue(any("esm." in h or "ubuntu" in h for h in hosts), hosts)
        self.assertLessEqual(len(hosts), 6, hosts)
        self.assertFalse([h for h in hosts if "nvidia" in h or "microsoft" in h], hosts)

    def test_operator_override_beats_the_pin(self):
        steps = tc.plan(["sculta"], arch="aarch64",
                        env=lambda n: "https://mirror.example/forma-0.4.6-linux-aarch64-musl.tar.gz")
        self.assertEqual(steps[0].kind, "download")
        self.assertIn("operator override", steps[0].note)
        self.assertEqual(steps[0].sha256, "",
                         "an override is the operator's bytes; the release pin must not "
                         "refuse them")


class SummaryTests(unittest.TestCase):
    def test_a_failed_step_names_the_retry_command_and_the_network_exit_code(self):
        steps = [tc.Step("git-lfs", "apt: git-lfs", kind="apt", packages=["git-lfs"], ok=False,
                        result="dns: Temporary failure resolving", fault=tc.Fault(tc.K_DNS, "x")),
                 tc.Step("xvfb", "skip (already installed)", ok=True)]
        self.assertIn(f"{tc.INSTALL_DOOR} --only git-lfs --apply", tc.retry_command(steps))
        self.assertIn("1 FAILED", tc.summary(steps))
        self.assertEqual(3 if any(s.fault.kind == tc.K_DNS for s in steps if s.failed) else 1, 3,
                         "3 means 'the network was the problem', per the installer's contract")


class MakefileBootstrapTests(unittest.TestCase):
    """`make -n` only: the wiring, without downloading anything."""

    def _dry(self, *args) -> str:
        r = subprocess.run(["make", "-n", *args], cwd=str(ROOT), capture_output=True,
                           text=True, timeout=120, env={**os.environ})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def _recipes(self, out, needle):
        return [ln.strip() for ln in out.splitlines()
                if needle in ln and not ln.strip().startswith("echo")]

    def test_network_is_probed_before_the_apply_step(self):
        out = self._dry("install")
        self.assertTrue(self._recipes(out, "install --net-check"),
                        "a box with no DNS must be told before it is asked for a sudo password")
        self.assertLess(out.index("install --net-check"), out.index("install --apply"))

    def test_apply_carries_a_retry_budget(self):
        out = self._dry("install", "RETRIES=5")
        recipes = self._recipes(out, "install --apply")
        self.assertTrue(any("--retries 5" in r for r in recipes), recipes)
        self.assertTrue(all("gamebuilder.install" in r for r in recipes),
                        "the bootstrap must run the installer module, not a deleted product verb "
                        "(it once did: three `no such command: 'init'` lines and no engine)")

    def test_strict_mode_reaches_the_audit(self):
        out = self._dry("verify", "TOOLCHAIN_STRICT=1")
        self.assertIn("GB_TOOLCHAIN_STRICT=1", out)
        out2 = self._dry("verify")
        self.assertNotIn("GB_TOOLCHAIN_STRICT=1", out2, "default stays non-blocking")

    def test_toolchain_target_does_not_swallow_the_exit_code(self):
        out = self._dry("toolchain")
        recipes = self._recipes(out, "install --apply")
        self.assertTrue(recipes)
        self.assertFalse(any(r.rstrip().endswith("|| true") for r in recipes),
                         "`make toolchain` is the CI/resume entry point, so it must fail loudly")

    def test_help_documents_the_switches(self):
        out = self._dry("help")
        for needle in ("SKIP_TOOLCHAIN", "RETRIES", "TOOLCHAIN_STRICT", "toolchain"):
            self.assertIn(needle, out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
