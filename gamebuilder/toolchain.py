"""Toolchain manifest + the network layer behind `python -m gamebuilder.install` / `make install`.

Why this exists separately from `cli.py`: `make install` is supposed to leave a box that can
build a game, and it didn't. Two failures kept happening and neither was visible in the output.

* A 30-second Wi-Fi/DHCP blip took systemd-resolved's uplink with it. Every apt step died on
  `Temporary failure resolving 'esm.ubuntu.com'` and every download on
  `URLError: Temporary failure in name resolution`. Nothing retried and nothing said *why*, so
  one blip cost git-lfs and the asset lane for the rest of the day, and `make install` still
  printed "ok: isolated prefix" underneath the wreckage.
* The asset lane's "aarch64" URL was the **x86_64** tarball (this happened with the Blender the
  lane has since replaced). It downloads fine, "installs" fine, and never runs — the probe goes
  back to MISSING with no explanation. The guard that caught it (check the ELF header, never the
  filename) stays, and the lane it now guards — sculta, which publishes proper static musl
  binaries for both linux architectures — is pinned by sha256 as well.

So: classify the failure before acting on it, retry only what is actually transient, resume large
downloads instead of starting over, check the release index and the ELF header instead of trusting
a filename, and let success be measured by running the binary — never by the installer's exit code.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import socket
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .util.procs import run_simple

# --------------------------------------------------------------------------- #
# failure taxonomy — the difference between "try again" and "give up loudly"
# --------------------------------------------------------------------------- #
K_DNS, K_REFUSED, K_TIMEOUT, K_TLS, K_HTTP, K_SIZE = "dns", "refused", "timeout", "tls", "http", "size"
K_ARCH, K_SUDO, K_EXEC, K_OTHER = "arch", "sudo", "exec", "other"

#: Worth another attempt: a lease renewal, a busy mirror, a stalled pipe.
RETRYABLE = {K_DNS, K_REFUSED, K_TIMEOUT, K_SIZE}
#: Things only the operator can fix: no sudo, wrong-arch binary, file that will not exec.
FATAL = {K_ARCH, K_SUDO, K_EXEC}

HINTS: dict[str, str] = {
    K_DNS: ("DNS did not answer. On this box systemd-resolved follows the DHCP lease, so the "
            "uplink disappears with the Wi-Fi; steps are retried and completed downloads are "
            "cached, so re-running `make install` after the network returns finishes the job."),
    K_REFUSED: ("the host resolved but the connection was refused or the network is unreachable "
                "— proxy/firewall, or the mirror is down. Force a mirror with GB_<DEP>_URL=<url>."),
    K_TIMEOUT: "the transfer stalled — re-run; the partial file is resumed, not restarted.",
    K_TLS: "TLS did not verify — clock skew or a captive portal; nothing is installed on a bad cert.",
    K_HTTP: "the mirror answered with an error — the path is wrong or the artefact moved.",
    K_SIZE: "the payload did not match its declared size or checksum — treated as corrupt, re-fetched.",
    K_ARCH: ("the binary is not for this CPU. sculta publishes static musl builds for both "
             "linux-aarch64 and linux-x86_64, so a mismatch means the pinned release moved or "
             "GB_SCULTA_URL points at a build for another machine; the sha256 pin refuses it "
             "before anything runs."),
    K_SUDO: "apt needs root: sudo is missing, or it needs a password this shell cannot type.",
    K_EXEC: "the downloaded file refused to execute — wrong architecture or a truncated archive.",
}

_DNS_PATTERNS = (r"temporary failure in name resolution", r"temporary failure resolving",
                 r"name or service not known", r"nodename nor servname", r"gaierror",
                 r"unable to resolve host", r"could not resolve host")
_TEXT_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (K_DNS, _DNS_PATTERNS),
    (K_EXEC, (r"exec format error", r"cannot execute binary file", r"bad interpreter")),
    (K_REFUSED, (r"connection refused", r"network unreachable", r"no route to host",
                 r"connection reset", r"failed to fetch")),
    (K_TLS, (r"certificate verify failed", r"ssl", r"handshake fail")),
    (K_TIMEOUT, (r"timed out", r"timeout")),
)


@dataclass
class Fault:
    """A classified failure. `kind` decides retry-vs-report; `hint` is for the human.

    `retryable` is derived from `kind` unless a caller states it explicitly — which is what keeps
    a 404 single-shot and a DNS blip retried, without every construction site having to remember.
    """

    kind: str
    detail: str
    hint: str = ""
    retryable: bool | None = None

    def __post_init__(self) -> None:
        self.detail = (self.detail or self.kind).strip()[:220]
        if not self.hint:
            self.hint = HINTS.get(self.kind, "")
        if self.retryable is None:
            self.retryable = self.kind in RETRYABLE

    def line(self) -> str:
        return f"{self.kind}: {self.detail}"


class FaultError(RuntimeError):
    def __init__(self, fault: Fault):
        super().__init__(fault.line())
        self.fault = fault


def _first_line(text: str, width: int = 200) -> str:
    for line in (text or "").splitlines():
        line = line.strip()
        if line and not line.startswith(("Ign:", "Get:", "Hit:")):
            return line[:width]
    return (text or "").strip()[:width]


def classify(obj: Any) -> Fault:
    """Turn an exception, a chunk of apt/engine log, or a ProcResult into a verdict."""
    if isinstance(obj, Fault):
        return obj
    if isinstance(obj, FaultError):
        return obj.fault
    if hasattr(obj, "stdout") and hasattr(obj, "stderr"):            # ProcResult
        if obj.timed_out:
            return Fault(K_TIMEOUT, f"{' '.join(obj.argv[:3])} timed out")
        text = f"{obj.stdout}\n{obj.stderr}\nexit {obj.exit_code}"
    elif isinstance(obj, urllib.error.HTTPError):
        retry_later = obj.code in (408, 425, 429, 500, 502, 503, 504, 509)
        return Fault(K_HTTP, f"HTTP {obj.code} {obj.reason}", retryable=retry_later)
    elif isinstance(obj, (socket.timeout, TimeoutError)):
        return Fault(K_TIMEOUT, f"{type(obj).__name__}: {obj}", retryable=True)
    elif isinstance(obj, socket.gaierror):
        return Fault(K_DNS, f"gaierror: {obj}", retryable=True)
    elif isinstance(obj, urllib.error.URLError):
        inner = getattr(obj, "reason", None)
        if isinstance(inner, socket.gaierror):
            return Fault(K_DNS, str(inner), retryable=True)
        if isinstance(inner, (socket.timeout, TimeoutError)):
            return Fault(K_TIMEOUT, str(inner), retryable=True)
        if isinstance(inner, ConnectionError):
            return Fault(K_REFUSED, str(inner), retryable=True)
        text = f"{type(obj).__name__}: {obj}"
    elif isinstance(obj, BaseException):
        text = f"{type(obj).__name__}: {obj}"
    else:
        text = str(obj)

    low = text.lower()
    for kind, pats in _TEXT_RULES:
        if any(re.search(p, low) for p in pats):
            return Fault(kind, _first_line(text), retryable=kind in RETRYABLE)
    if "not found" in low and "command" in low:
        return Fault(K_EXEC, _first_line(text))
    return Fault(K_OTHER, _first_line(text))


def dns_status(runner: Callable = run_simple) -> str:
    """Where DNS is actually going, so a `dns` fault names the thing to check."""
    try:
        r = runner(["resolvectl", "status"], cwd=Path("/"), timeout_s=6)
        servers = [ln.split(":", 1)[1].strip() for ln in (r.stdout or "").splitlines()
                   if ln.strip().startswith("Current DNS Server:")]
        if servers:
            return "uplink " + ", ".join(dict.fromkeys(servers))
    except Exception:                                        # noqa: BLE001 - probe, never fatal
        pass
    try:
        names = [ln.split()[1] for ln in Path("/etc/resolv.conf").read_text().splitlines()
                 if ln.strip().startswith("nameserver")]
        if names:
            return "resolv.conf " + ", ".join(names[:3])
    except OSError:
        pass
    return "resolver unknown"


# --------------------------------------------------------------------------- #
# retry — asymmetric on purpose
# --------------------------------------------------------------------------- #
def retry(fn: Callable[[], Any], *, attempts: int = 3,
          delays: tuple[float, ...] = (3.0, 10.0, 30.0),
          sleep: Callable[[float], None] = time.sleep,
          progress: Callable[[str], None] | None = None) -> Any:
    """Call `fn()` until it stops raising, retrying only faults that look transient.

    A 404 must not cost three attempts and three stack traces; a Wi-Fi blip must not cost the
    dependency. That asymmetry is the whole function, and it is why a two-second DNS outage no
    longer silently removes git-lfs from the box.
    """
    attempts = max(1, int(attempts))
    last: Fault | None = None
    for i in range(attempts):
        try:
            return fn()
        except FaultError as exc:
            last = exc.fault
        except Exception as exc:                             # noqa: BLE001 - classify, don't crash
            last = classify(exc)
        if last is None or not last.retryable or i == attempts - 1:
            break
        delay = delays[min(i, len(delays) - 1)]
        if progress:
            progress(f"    … {last.line()[:90]} — retry {i + 1}/{attempts - 1} in {delay:.0f}s")
        sleep(delay)
    raise FaultError(last or Fault(K_OTHER, "retry(): nothing was attempted"))


# --------------------------------------------------------------------------- #
# preflight — say "the network is down" once, before failing five times
# --------------------------------------------------------------------------- #
@dataclass
class HostProbe:
    host: str
    dns_ok: bool = False
    addresses: list[str] = field(default_factory=list)
    tcp_ok: bool = False
    detail: str = ""
    kind: str = ""

    @property
    def ok(self) -> bool:
        return self.dns_ok and self.tcp_ok

    def line(self) -> str:
        if self.ok:
            return f"{self.host} ok ({', '.join(self.addresses[:2])})"
        return f"{self.host} {self.kind or 'unreachable'} ({self.detail[:70]})"


def probe_host(host: str, port: int = 443, timeout_s: float = 4.0,
               resolver: Callable = socket.getaddrinfo,
               connect: Callable = socket.create_connection) -> HostProbe:
    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
        addrs = list(dict.fromkeys(i[4][0] for i in infos))
    except Exception as exc:                                 # noqa: BLE001
        f = classify(exc)
        return HostProbe(host=host, detail=f.detail, kind=f.kind)
    if not addrs:
        return HostProbe(host=host, detail="resolver returned no address", kind=K_DNS)
    last = ""
    for addr in addrs[:2]:
        try:
            conn = connect((addr, port), timeout=timeout_s)
            conn.close()
            return HostProbe(host=host, dns_ok=True, addresses=addrs, tcp_ok=True)
        except Exception as exc:                             # noqa: BLE001
            last = classify(exc).detail
    return HostProbe(host=host, dns_ok=True, addresses=addrs, detail=last, kind=K_REFUSED)


def preflight(urls: list[str], *, probe: Callable = probe_host) -> tuple[bool, list[HostProbe]]:
    """Resolve + TCP-connect every host the plan needs. Returns (all_ok, probes)."""
    hosts = list(dict.fromkeys(_host_of(u) for u in urls if u))
    probes = [probe(h) for h in hosts]
    return all(p.ok for p in probes), probes


def _host_of(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).hostname or url
    except ValueError:
        return url


#: Which apt hosts are worth probing: the Ubuntu archives and the ESM/apps mirrors — the ones
#: whose outage produced `Temporary failure resolving 'esm.ubuntu.com'`. Scraping every
#: third-party entry in sources.list.d (nvidia, google, nodesource…) asked the preflight about
#: twelve irrelevant hosts and took ten seconds to say nothing useful.
APT_HOST_HINTS = ("ubuntu", "esm.", "launchpad", "debian")


def apt_hosts() -> list[str]:
    """apt's own hosts, for the preflight — the ESM/apps mirrors are the first to bite."""
    hosts: list[str] = []
    for path in (Path("/etc/apt/sources.list"), *sorted(Path("/etc/apt/sources.list.d").glob("*.sources")),
                 *sorted(Path("/etc/apt/sources.list.d").glob("*.list"))):
        try:
            hosts += re.findall(r"https?://([\w.-]+)", path.read_text(errors="replace"))
        except OSError:
            continue
    hosts += ["esm.ubuntu.com", "ports.ubuntu.com", "archive.ubuntu.com"]
    keep = [h for h in dict.fromkeys(hosts) if any(k in h.lower() for k in APT_HOST_HINTS)]
    return keep[:6] or ["esm.ubuntu.com", "ports.ubuntu.com"]


# --------------------------------------------------------------------------- #
# downloads — atomic, resumable, cached, size- and checksum-checked
# --------------------------------------------------------------------------- #
def sha256_of(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for blob in iter(lambda: fh.read(chunk), b""):
            h.update(blob)
    return h.hexdigest()


def _looks_like_archive(path: Path, name: str = "") -> bool:
    """Magic bytes, not the filename — but the *intended* filename picks which magic to expect.

    A captive portal, or a mirror that 200-returns its own landing page, used to "download" a
    huge archive that then died inside tarfile with `compressor says: invalid data`.
    Checking the magic at fetch time names the real cause instead. The `name` parameter exists
    because the file being checked is usually still called `….part`, and `.part` tells you
    nothing about the format (that subtlety once let an HTML error page through as a .zip).
    """
    name = (name or path.name).lower()
    try:
        with path.open("rb") as fh:
            head = fh.read(6)
    except OSError:
        return False
    if name.endswith((".zip", ".tpz")):
        return zipfile.is_zipfile(path)
    if name.endswith((".tar.xz", ".xz")):
        return head[:5] == b"\xfd7zXZ"                      # xz magic: FD '7' 'z' 'X' 'Z' (+ version byte)
    if name.endswith((".tgz", ".tar.gz", ".gz")):
        return head[:2] == b"\x1f\x8b"
    return True


def cache_dir() -> Path:
    return Path(os.environ.get("GB_DOWNLOAD_DIR", "~/.cache/gamebuilder/downloads")).expanduser()


@dataclass
class Fetch:
    ok: bool
    path: Path | None = None
    bytes: int = 0
    sha256: str = ""
    url: str = ""
    attempts: int = 0
    from_cache: bool = False
    fault: Fault | None = None


def download(url: str, dest: Path, *, expect_sha: str = "", attempts: int = 3,
             delays: tuple[float, ...] = (3.0, 10.0, 30.0),
             opener: Callable = urllib.request.urlopen, min_bytes: int = 4096,
             timeout_s: float = 180.0, cache: Path | None = None, use_cache: bool = True,
             sleep: Callable[[float], None] = time.sleep,
             progress: Callable[[str], None] | None = None) -> Fetch:
    """Fetch `url` into `dest`. Completed archives are cached, so a re-run after a dead network
    does not re-pull 900 MiB — that is what makes `make install` resumable rather than nightly."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    cached = (cache or cache_dir()) / (urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1] or "download")

    def reuse(src: Path) -> Fetch:
        try:
            shutil.copyfile(src, dest)
        except OSError as exc:
            return Fetch(False, None, url=url, fault=classify(exc))
        return Fetch(True, dest, dest.stat().st_size, sha256_of(dest), url, from_cache=True)

    if use_cache and cached.is_file() and cached.stat().st_size >= min_bytes \
            and _looks_like_archive(cached):
        if not expect_sha or sha256_of(cached) == expect_sha:
            return reuse(cached)

    state: dict[str, Any] = {"attempts": 0, "resume": True, "expected": 0}

    def once() -> None:
        state["attempts"] += 1
        part = dest.with_name(dest.name + ".part")
        have = part.stat().st_size if (state["resume"] and part.is_file()) else 0
        headers = {"User-Agent": f"gamebuilder/{__version__}"}
        if have:
            headers["Range"] = f"bytes={have}-"
        req = urllib.request.Request(url, headers=headers)
        try:
            with opener(req, timeout=timeout_s) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                if have and status != 206:
                    have = 0                                  # mirror ignored Range: start over
                length = int(resp.headers.get("Content-Length") or 0)
                state["expected"] = (length + have) if status == 206 else length
                with part.open("ab" if have else "wb") as out:
                    got = have
                    while True:
                        blob = resp.read(1 << 20)
                        if not blob:
                            break
                        out.write(blob)
                        got += len(blob)
                        if progress and got // (64 << 20) != (got - len(blob)) // (64 << 20):
                            exp = state["expected"]
                            progress(f"    … {got >> 20} MiB" + (f" / {exp >> 20} MiB" if exp else ""))
        except urllib.error.HTTPError as exc:
            part.unlink(missing_ok=True)
            state["resume"] = False
            raise FaultError(classify(exc)) from exc
        except Exception as exc:                              # noqa: BLE001
            state["resume"] = False                           # a torn socket is not a resume point
            raise FaultError(classify(exc)) from exc

        size = part.stat().st_size if part.is_file() else 0
        if size < min_bytes:
            part.unlink(missing_ok=True)
            raise FaultError(Fault(K_SIZE, f"{size} bytes from {url} — that is an error page, "
                                           f"not an archive"))
        if not _looks_like_archive(part, dest.name):
            part.unlink(missing_ok=True)
            state["resume"] = False
            raise FaultError(Fault(K_SIZE, f"{url} is not a readable archive — a mirror landing "
                                           f"page saved under the wrong name", retryable=False))
        if state["expected"] and size != state["expected"]:
            state["resume"] = True                            # keep the bytes, ask for the rest
            raise FaultError(Fault(K_SIZE, f"got {size} of {state['expected']} bytes"))
        digest = sha256_of(part)
        if expect_sha and digest != expect_sha:
            part.unlink(missing_ok=True)
            state["resume"] = False
            raise FaultError(Fault(K_SIZE, f"SHA256 mismatch: got {digest[:16]}…, "
                                           f"expected {expect_sha[:16]}…"))
        part.replace(dest)
        state["digest"], state["size"] = digest, size

    try:
        retry(once, attempts=attempts, delays=delays, sleep=sleep, progress=progress)
    except FaultError as exc:
        dest.with_name(dest.name + ".part").unlink(missing_ok=True)
        return Fetch(False, None, url=url, attempts=state["attempts"], fault=exc.fault)
    except Exception as exc:                                  # noqa: BLE001
        return Fetch(False, None, url=url, attempts=state["attempts"], fault=classify(exc))

    try:                                                      # the next run starts from here
        cached.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(dest, cached)
    except OSError:
        pass
    return Fetch(True, dest, int(state.get("size") or dest.stat().st_size),
                 str(state.get("digest", "")), url, attempts=state["attempts"])


# --------------------------------------------------------------------------- #
# ELF honesty — a filename is not evidence of an architecture
# --------------------------------------------------------------------------- #
_ELF_MACHINES = {3: "x86", 8: "mips", 40: "arm", 62: "x86-64", 183: "aarch64", 243: "riscv"}
_EXPECTED_MACHINE = {"aarch64": ("aarch64", "arm"), "x86_64": ("x86-64",)}


def _machine_of(head: bytes) -> str:
    if len(head) < 20 or head[:4] != b"\x7fELF":
        return ""
    machine = int.from_bytes(head[18:20], "big" if head[5] == 2 else "little")
    return _ELF_MACHINES.get(machine, f"elf-machine-{machine}")


def elf_arch(path: Path) -> str:
    """Machine name from the ELF header; '' when the file is not an ELF binary."""
    try:
        with path.open("rb") as fh:
            return _machine_of(fh.read(20))
    except OSError:
        return ""


def payload_arch(archive: Path) -> str:
    """Architecture of the first ELF inside a .zip/.tpz/.tar.*, without extracting anything."""
    try:
        if archive.name.lower().endswith((".zip", ".tpz")):
            with zipfile.ZipFile(archive) as zf:
                for info in zf.infolist():
                    if info.is_dir() or info.file_size < 20:
                        continue
                    with zf.open(info) as fh:
                        head = fh.read(20)
                    if _machine_of(head):
                        return _machine_of(head)
            return ""
        with tarfile.open(archive, "r:*") as tf:
            for member in tf:
                if not member.isfile() or member.size < 20:
                    continue
                fh = tf.extractfile(member)
                if fh is None:
                    continue
                try:
                    head = fh.read(20)
                finally:
                    fh.close()
                if _machine_of(head):
                    return _machine_of(head)
    except Exception:                                         # noqa: BLE001 - audited separately
        return ""
    return ""


def check_arch(archive: Path, arch: str | None = None) -> Fault | None:
    """Refuse a payload built for another CPU — the x64-on-arm64 mistake, caught here."""
    arch = arch or platform.machine()
    want = _EXPECTED_MACHINE.get(arch)
    if not want:
        return None                                           # not a host we can judge
    got = payload_arch(archive)
    if not got:
        return None                                           # data-only archive (templates .tpz)
    if got in want:
        return None
    return Fault(K_ARCH, f"{archive.name} holds a {got} binary; this host is {arch}")


# --------------------------------------------------------------------------- #
# apt — refresh the index first, retry it, then --fix-missing for torn fetches
# --------------------------------------------------------------------------- #
@dataclass
class AptRun:
    ok: bool
    argv: list[str]
    exit_code: int = 0
    tail: str = ""
    attempts: int = 0
    fault: Fault | None = None


def _sudo_prefix() -> list[str]:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return []
    if shutil.which("sudo") is None:
        return ["__no_sudo__"]
    return ["sudo"]


def apt_update(*, cwd: Path, runner: Callable = run_simple, attempts: int = 3,
               sleep: Callable[[float], None] = time.sleep, force: bool = False,
               progress: Callable[[str], None] | None = None,
               max_age_s: float = 6 * 3600.0, stamp: Path | None = None) -> AptRun:
    """Refresh the package index unless a recent one is on disk.

    `apt-get install` fails on a *stale* index after a DNS outage too, so the refresh belongs in
    the install path rather than in a docstring telling the operator to run it manually.
    """
    argv = [*_sudo_prefix(), "apt-get", "update", "-qq"]
    if argv[0] == "__no_sudo__":
        return AptRun(False, argv[1:], 127, "sudo is required for the apt steps and is missing",
                      fault=Fault(K_SUDO, "sudo not found"))
    marker = stamp or (cache_dir() / "apt-updated")
    if not force and marker.is_file() and (time.time() - marker.stat().st_mtime) < max_age_s:
        return AptRun(True, argv, attempts=0)
    state = {"n": 0, "tail": ""}

    def once() -> None:
        state["n"] += 1
        r = runner(argv, cwd=cwd, timeout_s=900)
        state["tail"] = r.tail(6)
        if not r.ok:
            raise FaultError(classify(r))

    try:
        retry(once, attempts=attempts, sleep=sleep, progress=progress)
    except FaultError as exc:
        return AptRun(False, argv, 100, state["tail"], state["n"], exc.fault)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        pass
    return AptRun(True, argv, 0, "", state["n"])


def _installed(pkgs: list[str], *, cwd: Path, runner: Callable) -> bool:
    """apt's own bookkeeping, not our memory of what we asked for."""
    r = runner(["dpkg-query", "-Wf", "${Status} ${Version} ", *pkgs], cwd=cwd, timeout_s=60)
    if r.exit_code == 127:
        return True                                           # no dpkg-query here: let verify decide
    return "install ok installed" in (r.stdout + r.stderr)


def apt_install(pkgs: list[str], *, cwd: Path, runner: Callable = run_simple, attempts: int = 3,
                sleep: Callable[[float], None] = time.sleep,
                progress: Callable[[str], None] = None,
                updater: Callable[..., AptRun] = apt_update) -> AptRun:
    """Install apt packages. Ladder: install → refresh index → install → `--fix-missing`.

    Each rung fixes a different real failure: a blip mid-transfer leaves a half-downloaded .deb
    (`--fix-missing`), and a blip during the last `apt-get update` leaves an index that no longer
    matches the mirror (refresh, then retry).
    """
    prefix = _sudo_prefix()
    base = [*prefix, "apt-get", "install", "-y", "--no-install-recommends"]
    if prefix == ["__no_sudo__"]:
        return AptRun(False, base[1:], 127, "sudo is required for the apt steps and is missing",
                      fault=Fault(K_SUDO, "sudo not found"))
    state = {"n": 0, "tail": "", "argv": base}

    def rung(extra: list[str]) -> Callable[[], None]:
        argv = [*base, *extra, *pkgs]

        def once() -> None:
            state["n"] += 1
            state["argv"] = argv
            r = runner(argv, cwd=cwd, timeout_s=1800)
            state["tail"] = r.tail(8)
            if not r.ok:
                raise FaultError(classify(r))
        return once

    def attempt(extra: list[str]) -> AptRun | None:
        try:
            retry(rung(extra), attempts=attempts, sleep=sleep, progress=progress)
        except FaultError as exc:
            return AptRun(False, state["argv"], 100, state["tail"], state["n"], exc.fault)
        if _installed(pkgs, cwd=cwd, runner=runner):
            return AptRun(True, state["argv"], 0, state["tail"], state["n"])
        return AptRun(False, state["argv"], 100, state["tail"], state["n"],
                      Fault(K_EXEC, f"apt exited 0 but {' '.join(pkgs)} is still not usable"))

    # rung 1: plain install.
    res = attempt([])
    if res and res.ok:
        return res
    fault = res.fault if res else Fault(K_OTHER, "apt install failed")
    if fault.kind in FATAL and fault.kind != K_EXEC:
        return res or AptRun(False, base, 100, "", state["n"], fault)
    # rung 2: the index may be stale (a DNS blip usually leaves one behind) — refresh, retry.
    up = updater(cwd=cwd, runner=runner, attempts=attempts, sleep=sleep, force=True,
                 progress=progress)
    if not up.ok and up.fault is not None and up.fault.kind == K_DNS:
        return AptRun(False, state["argv"], 100, up.tail, state["n"], up.fault)
    res = attempt([])
    if res and res.ok:
        return res
    if res is not None:
        fault = res.fault or fault
    # rung 3: a partially-fetched archive.
    if fault.kind not in FATAL:
        res2 = attempt(["--fix-missing"])
        if res2 and res2.ok:
            return res2
        if res2 is not None:
            fault = res2.fault or fault
    return AptRun(False, state["argv"], 100, state["tail"], state["n"], fault)


# --------------------------------------------------------------------------- #
# the release index — pick a filename that exists instead of inventing one
# --------------------------------------------------------------------------- #
_INDEX_HREF = re.compile(r'href="[^"]*?(?P<name>[\w.+-]+\.(?:tar\.xz|tar\.gz|tgz|zip|tpz))"', re.I)


def list_index(url: str, *, opener: Callable = urllib.request.urlopen,
               timeout_s: float = 25.0) -> list[str]:
    """File names published at an Apache-style directory index."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"gamebuilder/{__version__}"})
        with opener(req, timeout=timeout_s) as resp:
            blob = resp.read(8 << 20).decode("utf-8", "replace")
    except Exception as exc:                                  # noqa: BLE001 - caller has a fallback
        raise FaultError(classify(exc)) from exc
    return sorted({m.group("name") for m in _INDEX_HREF.finditer(blob)})


def _ver_key(name: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", name)[:4]) or (0,)


def pick_release(url: str, *, want: str, min_version: str = "",
                 opener: Callable = urllib.request.urlopen) -> tuple[str, list[str]]:
    """Newest artefact at `url` whose name contains `want` **and** says linux.

    The `linux` requirement is deliberate: matching on `arm64` alone is exactly how the installer
    ended up pointing aarch64 at an x86_64 tarball (see the module docstring).
    """
    try:
        names = list_index(url, opener=opener)
    except FaultError:
        raise
    hits = [n for n in names if want.lower() in n.lower() and "linux" in n.lower()]
    if min_version:
        floor = tuple(int(x) for x in re.findall(r"\d+", min_version))
        hits = [n for n in hits if _ver_key(n) >= floor]
    if not hits:
        return "", names
    return max(hits, key=_ver_key), hits


# --------------------------------------------------------------------------- #
# the manifest
# --------------------------------------------------------------------------- #
#: name → tier. `required` blocks `make install`; `recommended` warns, and blocks under
#: TOOLCHAIN_STRICT=1 / GB_TOOLCHAIN_STRICT=1; `optional` stays silent unless the probe has a
#: true caveat to make public. scripts/verify_install.py keeps its own copy because it must run
#: standalone — tests/test_toolchain.py asserts the two agree, which is what catches drift.
TIERS: dict[str, str] = {"godot": "required", "git-lfs": "recommended", "xvfb": "recommended",
                         "sculta": "recommended", "godot-templates": "optional",
                         # A network lane: nothing to install, so it may never make an install red. It
                         # is checked the same way everything else here is — by asking the endpoint.
                         "asset-library": "optional",
                         # The model server is a *service*, not a binary: "installed" can only ever
                         # mean "the endpoint answers with the model". Recommended, not required — it
                         # is the brain the agent cannot think without, but a box with no DGX Spark /
                         # no docker can never run it, and a required lane would make `make install`
                         # fail on every machine that is not this one. A missing server is a warning
                         # that names the door, never a silent green.
                         "inference": "recommended"}

#: What a capability audit counts as "the toolchain", i.e. what `init` can actually install here.
#: It used to live beside `doctor`; with one command left, the set belongs to the lane that owns the
#: tiers, so an install audit and an installer can never disagree about what counts as missing.
COUNTED = {n for n, tier in TIERS.items() if tier in ("required", "recommended")}

#: Lanes with **no supported install path on this host** — deliberately absent from the manifest
#: rather than planned as "manual" noise. `init` will not fetch a random binary for them and
#: `doctor` must not count them as missing; the probes stay in `caps` so a hand-provided editor
#: The one door for "put this lane on the box". It is a module entry point and not a product
#: subcommand (`gamebuilder` ships exactly one verb, asserted in tests/test_cli_surface.py), and it
#: is a constant because a hint the model reads has to name a command that actually exists — the
#: one-command cutover deleted `gamebuilder init` and left ~20 hints telling the agent to run it.
INSTALL_DOOR = "python -m gamebuilder.install"

#: A lane with no supported install path on this host is *said*, never planned: the installer will
#: not offer to fetch a binary it cannot verify. Empty now that the Unity lane is out of the product
#: entirely (no tools, no caps probe, no config section — see git history); it stays as the place the
#: next such lane is recorded rather than being silently dropped from DEPS.
UNSUPPORTED: dict[str, str] = {}

#: How the GLB export lane is checked, in one place for the probe and the installer alike.
#: The evidence is a real eval that writes a real `glTF` file — magic bytes on disk, exit code
#: included but never alone. (The Blender lane this replaced needed a stdout token because
#: `blender -b --python-expr` exited **0** even when the exporter died; forma's exit codes are
#: meaningful — strict mode refuses approximate booleans with exit 3 and writes nothing.)
EXPORT_PROBE_SCRIPT = "gb_probe = box(1, 1, 1)\n"

GODOT_VERSION = os.environ.get("GB_GODOT_VERSION", "4.3")
SCULTA_VERSION = os.environ.get("GB_SCULTA_VERSION", "0.4.6")

#: What the asset library may pull without a human deciding, and what `init` warms the cache for.
#: `core/library.py` keeps its own copy (the lane must not import the installer); the agreement is
#: asserted in tests/test_toolchain.py, which is what catches drift between the two.
#: The licences the lane accepts by default, measured against the endpoint's own registry on this
#: box (`/assets/licenses/{spdx}` lists exactly these three; everything else it carries is one of
#: them). Two deliberate omissions: **CC-BY-SA** is share-alike — a real obligation on a shipped game,
#: so it belongs in an operator's `GB_ASSET_LIBRARY_LICENSES`, never in a default — and no licence the
#: registry does not list is pre-approved, because a shelf that gains a new licence tomorrow should
#: meet a decision, not a rule somebody wrote in advance.
LIBRARY_LICENSES = ["CC0-1.0", "CC-BY-4.0", "MIT"]
LIBRARY_BASE_URL = os.environ.get("GB_ASSET_LIBRARY_URL", "https://patch.gg/api/v1").rstrip("/")

DEPS: dict[str, dict[str, Any]] = {
    "git-lfs": {
        "purpose": "version large binaries (.fbx/.glb/.png/.ogg) instead of bloating git history",
        "apt": ["git-lfs"],
        "verify": ("git", ["lfs", "version"]),
        "size_mib": 5,
    },
    "xvfb": {
        "purpose": "a display server for engine passes that need GL/initialisation without a desktop",
        "apt": ["xvfb"],
        "verify": ("Xvfb", ["-version"]),
        "size_mib": 40,
    },
    "godot": {
        "purpose": "the primary headless engine lane (official linux.arm64 builds exist)",
        "url": {
            "aarch64": "https://github.com/godotengine/godot/releases/download/"
                       f"{GODOT_VERSION}-stable/Godot_v{GODOT_VERSION}-stable_linux.arm64.zip",
            "x86_64": "https://github.com/godotengine/godot/releases/download/"
                      f"{GODOT_VERSION}-stable/Godot_v{GODOT_VERSION}-stable_linux.x86_64.zip",
        },
        "install_dir": "~/.local/bin",
        "verify": ("godot", ["--headless", "--version"]),
        "size_mib": 120,
    },
    "godot-templates": {
        "purpose": "export templates — without these NOTHING can be built for any platform",
        "url": {"any": "https://github.com/godotengine/godot/releases/download/"
                       f"{GODOT_VERSION}-stable/Godot_v{GODOT_VERSION}-stable_export_templates.tpz"},
        "install_dir": "~/.local/share/godot/export_templates",
        # A data lane: nothing to execute, so the check is "the versioned directory is on disk
        # and is not empty" — which is also what Godot's exporter looks for.
        "verify": None,
        "verify_dir": "~/.local/share/godot/export_templates",
        "size_mib": 1200,
        "note": "large download; ~1.2 GiB. Needed only once you actually want a build.",
    },
    "sculta": {
        "purpose": "headless polyhedral modeling + GLB export (the asset pipeline)",
        # sculta (github.com/wrong-nebula/sculta, binary `forma`) publishes static musl
        # binaries for **both** linux architectures — the lane the Blender era could not have:
        # blender.org shipped no linux-arm64 build at all, so aarch64 ran Ubuntu's distro
        # package with a hand-declared numpy. Pinned by version AND sha256 (measured on this
        # box, v0.4.6: a beveled boolean-cut PBR prop exports to a real glTF GLB in ~2 ms at
        # ~13 MB peak RSS, statically linked, zero GPU).
        "url": {
            "aarch64": "https://github.com/wrong-nebula/sculta/releases/download/"
                       f"v{SCULTA_VERSION}/forma-linux-aarch64-musl.tar.gz",
            "x86_64": "https://github.com/wrong-nebula/sculta/releases/download/"
                      f"v{SCULTA_VERSION}/forma-linux-x86_64-musl.tar.gz",
        },
        "sha256": {
            "aarch64": "834b47f404d839d8c5e87c5c0948fba8868d5cf6e2d9c7588976b7ae2a8a8e51",
            "x86_64": "28716daf052b2cbb61773b75af420fb7f5ccf04e3617fb230baa583d2966fcd4",
        },
        "install_dir": "~/tools/sculta",
        # `--version` proves the binary *runs on this CPU* (the arch guard's job); the export
        # lane itself — a real eval writing a real glTF file — is measured by `caps.export_lane`,
        # which is what gates the lane. Forma's exit codes are meaningful (strict mode refuses
        # approximate booleans with exit 3 and writes nothing), so the magic bytes on disk are
        # the evidence, never the exit code alone.
        "verify": ("sculta", ["--version"]),
        "size_mib": 5,
        "note": ("static musl binary, no runtime deps (~1.7 MB). GB_SCULTA_VERSION=<v> moves the "
                 "pin (the sha256 must move with it or the fetch refuses); GB_SCULTA_URL=<url> "
                 "overrides with a build you trust."),
    },
    "inference": {
        # The brain. gamebuilder's reasoning, planning and review all run against a co-tenant
        # inference server — Qwen4-35B-FP8 served by the MiaAI-Lab/Qwen4-35B-FP8-DGX-Spark recipe
        # (TensorFold in a Docker container on :8888). It is a service, so this lane has no binary
        # to download and no apt package: "installed" is measured the only honest way there is —
        # the endpoint answering with the model, the same GET the agent's client makes.
        #
        # The lifecycle (probe → boot → install) lives in `model_server.py`; this entry only marks
        # the lane and its tier. The recipe repo, container name, image and weights are read from
        # the environment there (GB_MODEL_REPO / GB_MODEL_CONTAINER / …), because they are
        # deployment facts about one box, not per-project settings.
        "purpose": "the local model server (Qwen4-35B-FP8 on TensorFold) — the brain gamebuilder "
                   "thinks with; without it the agent cannot plan, build or review",
        "service": True,
        "verify": None,                       # the service step verifies by probing the endpoint
        "size_mib": 0,
        "note": ("a Docker service, not a binary: `make install` measures the endpoint and boots "
                 "the container when it is down. A box that was never set up is cloned, built and "
                 "downloaded here (~35 GiB) — GB_MODEL_AUTOSTART=0 stops a gamebuilder boot from "
                 "ever trying; the endpoint and model name come from GB_LLM_BASE_URL / GB_LLM_MODEL."),
    },
    "asset-library": {
        # The one lane here that installs nothing: the toolbox is a documented REST API plus
        # content-addressed CDN files, so "installed" can only ever mean *reachable and measured*.
        # The step therefore asks /health, reads /assets/count, and warms the licence-text cache for
        # the allowlist — so an offline run can still state a licence's duties from disk instead of
        # guessing them, and so `doctor` prints a number the endpoint gave us rather than a hope.
        "purpose": "open asset toolbox: 50k+ CC0/CC-BY models, sprites, materials, HDRI and audio, "
                   "searchable and vendorable over a public API",
        "net": {"base_url": LIBRARY_BASE_URL,
                "hosts": ["patch.gg", "assets.patchusercontent.com"],
                "licenses": LIBRARY_LICENSES},
        "verify_dir": "~/.cache/gamebuilder/library",
        "size_mib": 1,
        "note": ("no binary to install. Search and the file URLs are public; a sign-in-gated "
                 "download refuses until GB_ASSET_LIBRARY_TOKEN is exported (create one with "
                 "POST /tokens). GB_ASSET_LIBRARY_URL=<base> points the lane at a mirror; "
                 "GB_ASSET_LIBRARY=0 switches the lane off, and the sculta lane still generates "
                 "props offline."),
    },
}


def url_env(name: str) -> str:
    """`GB_SCULTA_URL` / `GB_GODOT_URL` — the operator's escape hatch for mirrors."""
    return os.environ.get(f"GB_{name.upper().replace('-', '_')}_URL", "").strip()


# --------------------------------------------------------------------------- #
# plan / apply
# --------------------------------------------------------------------------- #
@dataclass
class Step:
    """One line of the plan — and, after `apply_plan`, what actually happened to it."""

    name: str
    action: str
    tier: str = "recommended"
    purpose: str = ""
    note: str = ""
    size_mib: int = 0
    kind: str = ""                                            # "apt" | "download" | "net" | ""
    url: str = ""
    sha256: str = ""                                          # pinned payload digest (download lanes)
    hosts: list[str] = field(default_factory=list)             # net lanes: who must be reachable
    net: dict[str, Any] = field(default_factory=dict)          # net lanes: the endpoint contract
    install_dir: str = ""
    packages: list[str] = field(default_factory=list)
    verify: tuple[str, ...] | None = None
    verify_dir: str = ""                                    # data lanes: prove the files landed
    version_dir: str = ""                                   # export templates: <ver>/ subdir
    ok: bool | None = None                                    # None → not attempted
    result: str = ""
    attempts: int = 0
    fault: Fault | None = None

    @property
    def runnable(self) -> bool:
        return bool(self.kind) and self.ok is None

    @property
    def failed(self) -> bool:
        return self.ok is False


def _base(dep: dict[str, Any], name: str, arch: str = "") -> dict[str, Any]:
    sha = dep.get("sha256") or ""
    if isinstance(sha, dict):
        sha = sha.get(arch, "")
    return dict(tier=TIERS.get(name, "recommended"), purpose=dep.get("purpose", ""),
                note=dep.get("note", ""), size_mib=int(dep.get("size_mib") or 0),
                verify=dep.get("verify"), sha256=str(sha or ""),
                verify_dir=dep.get("verify_dir", ""),
                version_dir=dep.get("version_dir", ""))


def plan(names: list[str], *, have: dict[str, bool] | None = None, arch: str = "",
         reinstall: bool = False, env: Callable[[str], str] = url_env,
         opener: Callable = urllib.request.urlopen,
         progress: Callable[[str], None] | None = None) -> list[Step]:
    """Decide what to do for each dependency. No sudo, no writes; one read-only index query."""
    have = have or {}
    arch = arch or platform.machine()
    steps: list[Step] = []
    for name in names:
        dep = DEPS.get(name)
        if dep is None:
            steps.append(Step(name, f"unknown dependency — known: {', '.join(DEPS)}"))
            continue
        base = _base(dep, name, arch)
        if dep.get("service"):
            # The model server is a service, so "installed" can only mean "the endpoint answers
            # with the model" — which is exactly what `have` measured. Up ⇒ nothing to do; down ⇒
            # a service step that boots it (and installs it first on a box never set up). The
            # wording differs from the binary lanes on purpose: "already installed" would be a
            # claim about a file, and there is no file here.
            if have.get(name):
                steps.append(Step(name, "skip (already running)", ok=True, **base))
            else:
                steps.append(Step(name, "boot the model server (install it first if never set up)",
                                  kind="service", **base))
            continue
        if have.get(name) and not reinstall:
            steps.append(Step(name, "skip (already installed)", ok=True, **base))
            continue
        if dep.get("manual"):
            steps.append(Step(name, "manual — see note", **base))
            continue
        if dep.get("net"):
            net = dict(dep["net"] or {})
            override = env(name)
            if override:                                        # GB_ASSET_LIBRARY_URL, same as the client
                net = {**net, "base_url": override.strip().rstrip("/")}
            base_url = str(net.get("base_url") or "").rstrip("/")
            # the same cache the client reads, so a licence text `init` warmed is one an offline
            # `assets vendor` can still quote the duties from
            dest = Path(os.environ.get("GB_ASSET_LIBRARY_CACHE")
                        or dep.get("verify_dir") or "~/.cache/gamebuilder/library").expanduser()
            steps.append(Step(name, f"probe {base_url or '?'} and warm the licence cache",
                              kind="net", url=f"{base_url}/health" if base_url else "",
                              hosts=list(net.get("hosts") or []), net=net,
                              verify_dir=str(dest), install_dir=str(dest),
                              **_drop(base, "verify_dir")))
            continue
        if dep.get("apt"):
            steps.append(Step(name, "apt: " + " ".join(dep["apt"]), kind="apt",
                              packages=list(dep["apt"]), **base))
            continue

        override = env(name)
        if override:
            steps.append(Step(name, f"download → {Path(dep['install_dir']).expanduser()}",
                              kind="download", url=override,
                              install_dir=dep["install_dir"], sha256="",
                              note=f"operator override GB_{name.upper().replace('-', '_')}_URL "
                                   f"(an override is not the pinned release: no sha256 check)",
                              **_drop(base, "note", "sha256")))
            continue

        if dep.get("index"):
            fname, note = "", ""
            want = (dep.get("want") or {}).get(arch, "")
            if want:
                try:
                    fname, _hits = pick_release(dep["index"], want=want,
                                                min_version=dep.get("min_version", ""),
                                                opener=opener)
                except FaultError as exc:
                    note = f"release index unreachable ({exc.fault.kind}); " + exc.fault.hint
            if fname:
                if progress:
                    progress(f"    index says {dep['index'].rstrip('/').rsplit('/', 1)[-1]}/{fname}")
                steps.append(Step(name, f"download → {Path(dep['install_dir']).expanduser()}",
                                  kind="download", url=dep["index"].rstrip("/") + "/" + fname,
                                  install_dir=dep["install_dir"], **base))
                continue
            pkgs = dep.get(f"apt_{arch}") or []
            if pkgs:                                          # a distro package where no artefact exists
                steps.append(Step(name, "apt: " + " ".join(pkgs), kind="apt", packages=pkgs,
                                  note=(f"no {arch} artefact at the index — using the distro "
                                        f"package instead. " + (note or base["note"])).strip(),
                                  **_drop(base, "note")))
                continue
            steps.append(Step(name, "no build published for this architecture",
                              note=note or base["note"], **_drop(base, "note")))
            continue

        url = (dep.get("url") or {}).get(arch) or (dep.get("url") or {}).get("any")
        if not url:
            steps.append(Step(name, "no build published for this architecture", **base))
            continue
        steps.append(Step(name, f"download → {Path(dep['install_dir']).expanduser()}",
                          kind="download", url=url, install_dir=dep["install_dir"], **base))
    return steps

def _drop(d: dict, *keys: str) -> dict:
    return {k: v for k, v in d.items() if k not in keys}


def apply_plan(steps: list[Step], *, cwd: Path, arch: str = "", attempts: int = 3,
               runner: Callable = run_simple, opener: Callable = urllib.request.urlopen,
               sleep: Callable[[float], None] = time.sleep, expect_sha: str = "",
               progress: Callable[[str], None] = print, installer: Callable = apt_install,
               fetcher: Callable = download, on_path: Path | None = None) -> list[Step]:
    """Execute the plan. Never raises: every step ends as ok, or missing with a classified fault."""
    arch = arch or platform.machine()
    on_path = on_path or (Path.home() / ".local/bin")
    for step in (s for s in steps if s.runnable):
        try:
            if step.kind == "apt":
                _apply_apt(step, cwd=cwd, attempts=attempts, runner=runner, sleep=sleep,
                           progress=progress, installer=installer)
            elif step.kind == "download":
                _apply_download(step, cwd=cwd, arch=arch, attempts=attempts, runner=runner,
                                sleep=sleep, expect_sha=expect_sha, progress=progress,
                                fetcher=fetcher, on_path=on_path)
            elif step.kind == "net":
                _apply_net(step, attempts=attempts, sleep=sleep, progress=progress,
                           opener=opener)
            elif step.kind == "service":
                _apply_service(step, cwd=cwd, progress=progress)
        except FaultError as exc:
            step.ok, step.fault, step.result = False, exc.fault, exc.fault.line()
        except Exception as exc:                              # noqa: BLE001 - the loop must survive
            step.fault = classify(exc)
            step.ok, step.result = False, step.fault.line()
    return steps


def _apply_service(step: Step, *, cwd: Path, progress: Callable) -> None:
    """The model-server lane: measure the endpoint, boot the container, install if never set up.

    This is the one lane whose "install" is really "bring a service up". ``model_server.ensure``
    owns the whole lifecycle and the one measurement that matters (the endpoint answering with
    ``cfg.llm.model``); this only hands it the project config and turns its answer into a step
    verdict. ``allow_install=True`` is right here and wrong everywhere else: ``make install`` is
    the place a 35 GiB first-time setup belongs, and a gamebuilder boot (which passes
    ``allow_install=False``) must never discover one mid-session.
    """
    from .config import load_config                            # noqa: PLC0415 - the door is one import
    from .model_server import ensure                           # noqa: PLC0415

    progress("  the model server: measuring the endpoint …")
    try:
        cfg = load_config(workspace=cwd)
    except Exception as exc:                                  # noqa: BLE001 - a config we cannot read is a fact
        step.ok, step.result = False, f"could not load the project config: {exc}"
        step.fault = Fault(K_OTHER, step.result)
        return
    res = ensure(cfg, allow_install=True, say=progress)
    step.ok, step.result = res.ok, res.detail
    if not res.ok:
        step.fault = Fault(K_OTHER, res.detail)


def _apply_apt(step: Step, *, cwd: Path, attempts: int, runner: Callable, sleep: Callable,
               progress: Callable, installer: Callable) -> None:
    progress(f"  installing {step.name} via apt ({' '.join(step.packages)})")
    res = installer(step.packages, cwd=cwd, runner=runner, attempts=attempts, sleep=sleep,
                    progress=progress)
    step.attempts = res.attempts
    if not res.ok:
        step.fault = res.fault or classify(res.tail or f"apt exited {res.exit_code}")
        tail = _first_line(res.tail) or step.fault.line()
        step.ok, step.result = False, tail
        return
    _verify_step(step, cwd=cwd, runner=runner)


def _apply_download(step: Step, *, cwd: Path, arch: str, attempts: int, runner: Callable,
                    sleep: Callable, expect_sha: str, progress: Callable, fetcher: Callable,
                    on_path: Path) -> None:
    dest_dir = Path(step.install_dir).expanduser()
    fname = urllib.parse.urlsplit(step.url).path.rsplit("/", 1)[-1] or f"{step.name}.bin"
    dest = dest_dir / fname
    progress(f"  downloading {step.name} → {dest}")
    # The CLI's --sha256 wins; otherwise the manifest's own pin for this step. An operator
    # URL override carries no pin (said in the step's note), so nothing is checked there.
    pin = expect_sha or step.sha256 or ""
    got = fetcher(step.url, dest, expect_sha=pin, attempts=attempts, sleep=sleep,
                  progress=progress, min_bytes=1 << 16 if dest.suffix != "" else 1024)
    step.attempts = got.attempts
    if not got.ok:
        step.fault = got.fault or Fault(K_OTHER, "download failed")
        step.ok, step.result = False, step.fault.line()
        return
    bad = check_arch(dest, arch)                              # the x64-on-arm64 guard
    if bad:
        dest.unlink(missing_ok=True)
        step.ok, step.fault, step.result = False, bad, bad.line()
        return
    progress(f"    sha256 {got.sha256[:20]}… ({got.bytes >> 20} MiB"
             f"{', from cache' if got.from_cache else ''})")
    exe = _install(step, dest, dest_dir, on_path=on_path, progress=progress)
    _verify_step(step, cwd=cwd, runner=runner, exe=exe)


def _get_json(url: str, *, opener: Callable = urllib.request.urlopen,
              timeout_s: float = 25.0) -> dict[str, Any]:
    """One GET, parsed, with the installer's fault taxonomy. Raises FaultError."""
    req = urllib.request.Request(url, headers={"User-Agent": f"gamebuilder/{__version__}",
                                               "Accept": "application/json"})
    try:
        with opener(req, timeout=timeout_s) as resp:
            blob = resp.read(4 << 20)
    except Exception as exc:                                    # noqa: BLE001 - classified below
        raise FaultError(classify(exc)) from exc
    try:
        doc = json.loads(blob.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError as exc:
        raise FaultError(Fault(K_SIZE, f"{url} answered non-JSON: {exc}",
                               hint="a captive portal or a changed API; open the endpoint in a "
                                    "browser and see what actually answered")) from exc
    if not isinstance(doc, dict):
        raise FaultError(Fault(K_SIZE, f"{url} answered {type(doc).__name__}"))
    err = doc.get("error")
    if isinstance(err, dict):
        raise FaultError(Fault(K_HTTP, f"{url} → {err.get('code')}: {str(err.get('message'))[:120]}",
                               retryable=str(err.get("code")) in ("rate_limited", "unavailable")))
    return doc


def _apply_net(step: Step, *, attempts: int, sleep: Callable, progress: Callable,
               opener: Callable = urllib.request.urlopen) -> None:
    """A lane with nothing to install is still measured, not assumed.

    Success here is: `/health` says ok, `/assets/count` gives a number, and the licence texts the
    project may rely on are on disk. That last part is why this is an install step at all — an
    offline run can then still state a CC-BY asset's duties from the cache instead of inventing them.
    """
    net = step.net or {}
    base = str(net.get("base_url") or "").rstrip("/")
    if not base:
        step.fault = Fault(K_OTHER, "the asset library lane has no base url",
                           hint="GB_ASSET_LIBRARY_URL=https://host/api/v1, or unset it for the "
                                "published endpoint")
        step.ok, step.result = False, step.fault.line()
        return
    progress(f"  probing the asset library at {base}")
    state = {"n": 0}

    def once() -> dict[str, Any]:   # noqa: ANN202 - local
        state["n"] += 1
        health = _get_json(f"{base}/health", opener=opener)
        if not health.get("ok"):
            raise FaultError(Fault(K_HTTP, f"{base}/health did not report ok",
                                   hint="the endpoint answered but says it is down; retry later or "
                                        "point GB_ASSET_LIBRARY_URL at a mirror"))
        return health

    try:
        health = retry(once, attempts=attempts, sleep=sleep, progress=progress)
    except FaultError as exc:
        step.ok, step.fault, step.result = False, exc.fault, exc.fault.line()
        return
    try:
        total = int(_get_json(f"{base}/assets/count", opener=opener).get("total") or 0)
    except FaultError as exc:
        step.ok, step.fault, step.result = False, exc.fault, exc.fault.line()
        return
    if total <= 0:
        step.fault = Fault(K_SIZE, "the library reported 0 assets — nothing to build with",
                           hint="the endpoint answered but the catalogue is empty; check "
                                f"{base}/assets/status before pointing the factory at it")
        step.ok, step.result = False, step.fault.line()
        return
    cache = Path(step.verify_dir or step.install_dir or "~/.cache/gamebuilder/library").expanduser()
    from .core.library import licence_cache_name      # one spelling; the client reads what we write
    warmed, absent, missing = [], [], []
    for spdx in (net.get("licenses") or []):
        try:
            doc = _get_json(f"{base}/assets/licenses/"
                            f"{urllib.parse.quote(str(spdx), safe='')}", opener=opener)
        except FaultError as exc:
            # "not in the registry" is a fact about the shelf, not a fault: the registry lists the
            # licences its own assets actually carry. Calling it `missing` made a green install read
            # as though something had broken.
            why = f"{exc.fault.kind} {exc.fault.detail}".lower()
            (absent if ("404" in why or "not_found" in why or "not in the library" in why)
             else missing).append(str(spdx))
            continue
        if not doc.get("spdx"):
            missing.append(str(spdx))
            continue
        try:
            out = cache / "licenses" / licence_cache_name(spdx)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            warmed.append(str(spdx))
        except OSError:
            missing.append(str(spdx))
    try:                                                        # what `doctor` prints, with a timestamp
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "health.json").write_text(json.dumps(
            {"ts": time.time(), "base_url": base, "total": total, "environment":
             health.get("environment") or "", "licenses": warmed}, ensure_ascii=False),
            encoding="utf-8")
    except OSError:
        pass
    if not warmed:
        step.fault = Fault(K_OTHER, f"reachable but no licence text could be cached "
                                   f"({', '.join(missing) or 'none asked'})",
                           hint="licences are what makes a third-party asset safe to ship; without "
                                "them the lane would be vendoring on trust")
        step.ok, step.result = False, step.fault.line()
        return
    step.attempts = state["n"]
    step.ok = True
    step.result = (f"{total:,} assets reachable; {len(warmed)} licence text(s) cached"
                   + (f"; not on the shelf: {', '.join(absent[:3])} — nothing catalogued carries "
                      f"them, so widening GB_ASSET_LIBRARY_LICENSES to include them is a decision, "
                      f"not a default" if absent else "")
                   + (f"; could not cache: {', '.join(missing[:3])}" if missing else ""))


def _install(step: Step, archive: Path, dest_dir: Path, *, on_path: Path,
             progress: Callable) -> Path | None:
    """Unpack and hand back the runnable file, so verification points at the real binary."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = archive.name.lower()
    written: list[Path] = []
    if name.endswith((".zip", ".tpz")):
        with zipfile.ZipFile(archive) as zf:
            written = [dest_dir / m for m in zf.namelist()]
            zf.extractall(dest_dir)
    elif name.endswith((".tar.xz", ".tgz", ".tar.gz")):
        with tarfile.open(archive, "r:*") as tf:
            written = [dest_dir / m.name for m in tf.getmembers() if m.isfile()]
            tf.extractall(dest_dir, filter="data")
    else:
        return None                                           # raw file: nothing unpacked
    exe = _pick_exe(written, step.name)
    if exe is None and not step.version_dir:
        raise FaultError(Fault(K_OTHER, f"{archive.name} unpacked into {dest_dir} but holds no "
                                        f"`{step.name}` executable"))
    if step.version_dir:
        _flatten_templates(dest_dir, step.version_dir)
    if exe is None:
        return None
    try:
        exe.chmod(0o755)
    except OSError:
        pass
    for link in (dest_dir / step.name, on_path / step.name):
        try:
            if link.is_symlink() or not link.exists():
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(exe)
                progress(f"    linked {link} → {exe.name}")
        except OSError:
            pass                                              # someone else owns that name: said below
    return exe


def _flatten_templates(dest_dir: Path, version_dir: str) -> None:
    """Godot wants `export_templates/<version>/*`, the .tpz ships `templates/*`.

    Leaving the archive's own layout in place is the silent failure: `godot --headless
    --export-release` then reports "no export templates for this version" even though 1.2 GiB of
    them are sitting on disk.
    """
    src = dest_dir / "templates"
    if not src.is_dir():
        return
    target = dest_dir / version_dir
    try:
        target.mkdir(parents=True, exist_ok=True)
        for entry in src.iterdir():
            dest = target / entry.name
            if dest.exists():
                continue
            shutil.move(str(entry), str(dest))
        if not any(src.iterdir()):
            src.rmdir()
    except OSError:
        pass


def _pick_exe(written: list[Path], name: str) -> Path | None:
    """The engine binary inside an unpacked tree — by name first, then any ELF, shallowest wins."""
    named = [p for p in written if p.is_file() and name in p.name.lower()]
    for cand in sorted(named, key=lambda p: (len(p.parts), str(p))):
        if os.access(cand, os.X_OK) or elf_arch(cand):
            return cand
    for path in (p for p in written if p.is_file()):
        if elf_arch(path):
            return path
    return None


def _verify_step(step: Step, *, cwd: Path, runner: Callable, exe: Path | None = None) -> None:
    """Success is measured by the binary answering, never by the installer's exit code.

    A third tuple element is a token that must appear in the output — for the engines whose
    CLI exits 0 no matter what the embedded script did (blender being the reason it exists).
    """
    spec = step.verify
    if not spec:
        # Data lanes (export templates) have nothing to execute: the honest check is that the
        # files are where the engine will look for them.
        target = Path(step.verify_dir).expanduser() if step.verify_dir else None
        if target is None:
            step.ok, step.result = True, "installed"
            return
        if target.is_dir() and any(target.rglob("*")):
            step.ok, step.result = True, f"{target} populated"
        else:
            step.fault = Fault(K_OTHER, f"{target} is empty or missing — nothing to export with")
            step.ok, step.result = False, step.fault.line()
        return
    binary, args = spec[0], list(spec[1])
    expect = spec[2] if len(spec) > 2 else ""
    path = str(exe) if exe else binary
    r = runner([path, *args], cwd=cwd, timeout_s=120)
    out = (r.stdout + "\n" + r.stderr).strip()
    if r.ok and out and (not expect or expect in out):
        line = next((ln.strip() for ln in out.splitlines() if ln.strip()
                     and (not expect or expect not in ln)), "") or out.splitlines()[0].strip()
        step.ok, step.result = True, line[:120]
        return
    fault = classify(out or f"{path} {' '.join(args)} exited {r.exit_code}")
    if expect and expect not in out:
        fault = Fault(K_EXEC, f"{path} ran but the {step.name} lane did not answer "
                             f"({expect}): {_first_line(out) or 'no output'}")
    elif fault.kind not in FATAL:
        fault = Fault(fault.kind, f"{path} {' '.join(args)} did not run: {fault.detail}")
    step.ok, step.fault, step.result = False, fault, fault.line()


# --------------------------------------------------------------------------- #
# summaries
# --------------------------------------------------------------------------- #
def urls_in(steps: list[Step]) -> list[str]:
    return [s.url for s in steps if s.kind == "download" and s.url]


def summary(steps: list[Step]) -> str:
    """One line: what the machine can now do, and what it still cannot."""
    done = [s.name for s in steps if s.ok]
    bad = [s.name for s in steps if s.failed]
    skipped = [s.name for s in steps if not s.kind and s.ok is not False]
    parts = []
    if done:
        parts.append(f"{len(done)} installed/verified: {', '.join(done)}")
    if skipped:
        parts.append(f"{len(skipped)} already present")
    if bad:
        parts.append(f"{len(bad)} FAILED: {', '.join(bad)}")
    return "; ".join(parts) or "nothing to do"


def retry_command(steps: list[Step]) -> str:
    bad = [s.name for s in steps if s.failed]
    return f"{INSTALL_DOOR} --only {','.join(bad)} --apply" if bad else ""
