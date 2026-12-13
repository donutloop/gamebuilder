#!/usr/bin/env python3
"""Fast test lane — run the suite concurrently without breaking the box's invariants.

Why this exists: the serial suite (`python3 -m unittest discover -s tests -t .`) is ~9 minutes
on `spark-453b`, and every lane change wants a full pass, so the cheap feedback loop had been
"run it before bed". Speed here is bounded by the same two facts the product is built around,
and ignoring them is how you wedge a box that has no usable OOM-killer:

* **One GPU seat.** Inside one process `safety/gpu.py` guarantees device passes never overlap
  each other or a live completion. Across *worker processes* that guarantee does not exist, so
  the runner restores it: every module that touches an engine, the seat or the endpoint runs in
  the `box` lane, which has exactly one slot.
* **One endpoint, four slots** (`MAX_NUM_SEQS=4`): the live-endpoint module is `box` too, and
  the box lane never overlaps itself, so a device pass can never sit next to a completion.

Everything else — the offline parsers, ledgers, schemas, guards, the fake asset API, stub HTTP
servers on ephemeral ports — is pure CPU and fans out over `--jobs` workers, one module per
worker process.

*Which* lane a module belongs to is **measured, not guessed**: each worker runs under
`scripts/lane_probe.py`, which counts engine spawns, endpoint connects and seat acquisitions, and
bills them in a `##LANE {json}` trailer. `tests/lanes.json` is that measurement, checked in with
its host and timestamp. A module absent from the table runs in the `box` lane (safe default) and
is reported as unmeasured; a `light` module that turns out to have touched the seat is a hard
failure of the *run*, because the lane table just lied about the one thing it promises.

Usage:
    python3 scripts/parallel_tests.py                    # everything, parallel
    python3 scripts/parallel_tests.py --report           # per-module seconds/lane
    python3 scripts/parallel_tests.py core llm           # a subset
    python3 scripts/parallel_tests.py --calibrate        # re-measure the lane table (serial)
    python3 scripts/parallel_tests.py --serial           # the authoritative serial pass
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = Path(__file__).resolve().parent
DEFAULT_TESTS = ROOT / "tests"
LANES = DEFAULT_TESTS / "lanes.json"
WORKER = SCRIPTS / "lane_worker.py"


def tests_dir() -> Path:
    """Where the suite lives. Overridable so `tests/test_parallel_runner.py` can drive this
    scheduler over fixture modules — testing a scheduler against a stub is how a scheduler ships
    broken."""
    return Path(os.environ.get("GB_TESTS_DIR") or DEFAULT_TESTS)


def lanes_path() -> Path:
    """The lane table belongs to the suite it measured — a fixture suite gets its own."""
    return tests_dir() / "lanes.json"

#: What a lane decision means, stated as counts and measured on this box — not vibes.
#: `seat` is the invariant itself: `safety/gpu.py` promises one device pass at a time inside a
#: process, and the box lane is what keeps that promise across worker processes.
SEAT_LIMIT = 1
#: Completions before a module counts as *driving* inference. One. `lane_probe` counts POSTs to
#: `/v1/chat/completions` — the thing that holds one of the endpoint's four slots — and not the
#: health probes every spawned CLI fires at `/v1/models`, which the model answers in milliseconds
#: and which are not contention. A module that has had the model think for it must not overlap
#: another one's, or `MAX_NUM_SEQS=4` becomes a suggestion.
LIVE_LIMIT = 1
#: A `--version` probe or the fake sculta binary in tests/fakes is 1-4 spawns. A module booting real
#: engines 20 times is doing device work and must not overlap another one's.
ENGINE_LIMIT = 20

#: Per-worker memory estimate (a CPython that imports this package). Engine boots the workers
#: pay for go through the product's own admission control, not this number.
WORKER_MEM_GIB = 0.20
#: Never plan a run that would push MemAvailable below this — AGENTS.md keeps the watchdog floor
#: at 10 GiB and the box has no OOM-killer to recover from being wrong.
MEM_FLOOR_GIB = 9.0

_OUT = threading.Lock()


@dataclass
class Result:
    module: str
    lane: str = "box"                                     # what the scheduler *decided*; the
    rc: int = -1
    tests: int = 0
    skipped: int = 0
    seconds: float = 0.0
    started: float = 0.0
    ended: float = 0.0
    tail: str = ""
    timed_out: bool = False
    scarce: dict = field(default_factory=dict)      # {"engine": n, "live": n, "seat": n}
    # measured honesty of `lane`: a light module that touched the seat is a lie by lanes.json

    @property
    def ok(self) -> bool:
        return self.rc == 0 and not self.timed_out and self.tests > 0

    @property
    def touched_scarce(self) -> bool:
        """Measured against the same thresholds the scheduler used: a light module that boots one
        fake sculta or says hello to the endpoint is fine; one that holds the seat is a lie."""
        s = self.scarce or {}
        return _heavy(int(s.get("seat") or 0), SEAT_LIMIT, "seat") \
            or _heavy(int(s.get("live") or 0), LIVE_LIMIT, "live") \
            or _heavy(int(s.get("engine") or 0), ENGINE_LIMIT, "engine")


@dataclass
class Plan:
    jobs: int = 4
    timeout_s: float = 900.0
    tail_bytes: int = 6000
    modules: list = field(default_factory=list)
    tests_dir: Path = DEFAULT_TESTS
    lanes: dict = field(default_factory=dict)
    serial: bool = False


# --------------------------------------------------------------------------- lane table

def load_lanes(path: Path | None = None) -> dict:
    try:
        doc = json.loads((path or lanes_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc.get("modules") or {}


def _heavy(value: int, limit: int, name: str) -> bool:
    return value >= limit


def is_heavy(rec: dict) -> bool:
    """Does this measured record mean "must not share the wall clock with another such module"?"""
    return (_heavy(int(rec.get("seat") or 0), SEAT_LIMIT, "seat")
            or _heavy(int(rec.get("live") or 0), LIVE_LIMIT, "live")
            or _heavy(int(rec.get("engine") or 0), ENGINE_LIMIT, "engine"))


def lane_of(module: str, plan: Plan) -> str:
    """`box` (one slot) or `light` (fan out). Unmeasured is box: the safe answer wins."""
    rec = plan.lanes.get(module) or {}
    forced = rec.get("force_lane")
    if forced in ("box", "light"):
        return forced
    return "box" if (not rec or is_heavy(rec)) else "light"


# --------------------------------------------------------------------------- discovery

def discover(only: list[str] | None = None, where: Path | None = None) -> list[tuple[str, Path]]:
    out = [(f"tests.{f.stem}", f) for f in sorted((where or tests_dir()).glob("test_*.py"))]
    if not only:
        return out

    def norm(s: str) -> str:
        s = s.strip().replace("\\", "/").rstrip("/")
        if s.endswith(".py"):
            s = s[:-3]
        s = s.split("/")[-1]
        for pre in ("tests.", "test_"):
            if s.startswith(pre):
                s = s[len(pre):]
        return s

    want = {norm(o) for o in only}
    picked = [(m, f) for (m, f) in out if f.stem[len("test_"):] in want
              or f.stem in want]
    got = {norm(f.stem) for _, f in picked}
    for name in sorted(want - got):                     # a typo must not quietly run nothing
        print(f"no such test module: {name}", file=sys.stderr)
    return picked


# --------------------------------------------------------------------------- probes

def mem_available_gib() -> float:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1048576.0
    except (OSError, ValueError, IndexError):
        return 0.0                                      # blind, not fatal
    return 0.0


def planned_jobs(requested: int | None) -> int:
    """How many light workers this box can afford right now — a probe, not a constant."""
    cores = os.cpu_count() or 4
    avail = mem_available_gib()
    affordable = max(1, int((avail - MEM_FLOOR_GIB) / WORKER_MEM_GIB)) if avail > 0 else 4
    cap = max(1, min(max(1, cores - 2), 12, affordable))
    return max(1, min(requested, cap)) if requested else cap


def count_tests(names: list[str] | None = None, where: Path | None = None) -> int:
    """The serial loader's own count — the honesty gate. The parallel run must bill exactly the
    number of tests the serial suite would have run, or it is hiding modules."""
    where = where or tests_dir()
    holder = str(where.parent)
    inserted = holder not in sys.path
    if inserted:
        sys.path.insert(0, holder)
    try:
        loader = unittest.TestLoader()
        suite = loader.discover(str(where), top_level_dir=holder)
        if loader.errors:
            for err in loader.errors:
                print(err, file=sys.stderr)
        if names:
            want = set(names)
            suite = _filter(suite, want)
        return _suite_count(suite)
    finally:
        if inserted:
            sys.path.remove(holder)


def _filter(suite, want: set[str]):
    keep = unittest.TestSuite()
    for item in suite:
        if isinstance(item, unittest.TestCase):
            if f"tests.{item.__class__.__module__.split('.')[-1]}" in want:
                keep.addTest(item)
        else:
            for sub in _filter(item, want)._tests:
                keep.addTest(sub)
    return keep


def _suite_count(suite) -> int:
    n = 0
    for item in suite:
        n += 1 if isinstance(item, unittest.TestCase) else _suite_count(item)
    return n


# --------------------------------------------------------------------------- one worker

def run_one(mod_name: str, path: Path, plan: Plan) -> Result:
    res = Result(module=mod_name, lane=lane_of(mod_name, plan))
    # Two properties, both learned the hard way.
    #
    # **Unique** (not named after the module): two `test_core.py` files — one in the repo, one in a
    # runner-test directory — used to share a TMPDIR, and the second worker's clean-up deleted the
    # first one's fixtures mid-test.
    #
    # **Outside the repo**: putting the scratch root under `build/` looked tidy and broke the git
    # lane — a checkpoint test whose workspace sat inside an *ignored* directory failed with
    # "The following paths are ignored by one of your .gitignore files: build", which is the loop's
    # rollback net failing for a reason that has nothing to do with rollback.
    tmp = Path(tempfile.mkdtemp(prefix=f"gb-{path.stem}-"))
    res.tmp = tmp
    env = dict(os.environ)
    env["TMPDIR"] = str(tmp)                            # a private temp root per module: two
    env.pop("PYTHONPATH", None)                          # workers must never share one path
    cmd = [sys.executable, "-W", "ignore::ResourceWarning", str(WORKER), mod_name]
    # The worker imports `tests.<module>`, so its package root is the directory *containing*
    # tests/ — the checkout for a real run, a temp directory for the runner's own tests. The
    # checkout stays on the path either way: fixtures still import gamebuilder.
    work = plan.tests_dir.parent
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys([str(work), str(ROOT)]))
    t0 = time.monotonic()
    res.started = t0
    try:
        proc = subprocess.Popen(cmd, cwd=str(work), env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, start_new_session=True)
    except OSError as exc:                              # pragma: no cover - spawn failure
        res.tail = f"{mod_name}: spawn failed: {exc}"
        res.ended = time.monotonic()
        res.seconds = res.ended - t0
        return res
    timed_out = [False]

    def kill() -> None:
        timed_out[0] = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()

    timer = threading.Timer(plan.timeout_s, kill)
    timer.start()
    try:
        out = proc.communicate()[0] or ""
    finally:
        timer.cancel()
    res.ended = time.monotonic()
    res.seconds = res.ended - t0                        # one clock for started/ended, or the
    res.timed_out = timed_out[0]                        # overlap math means nothing
    res.rc = proc.returncode if proc.returncode is not None else 1
    res.tests, res.skipped, res.scarce = _parse(out)
    if res.timed_out:
        res.rc = 124
    if not (res.scarce or {}):                          # no trailer: we cannot bill the seat, so
        res.lane = "box"                                # trust the table only in the safe
    over = out[-plan.tail_bytes:] if len(out) > plan.tail_bytes else out
    res.tail = (f"--- {mod_name} "
                f"{'TIMEOUT after ' + str(int(plan.timeout_s)) + 's' if res.timed_out else 'exit ' + str(res.rc)} ---\n"
                f"{over}\n")
    shutil.rmtree(tmp, ignore_errors=True)
    with _OUT:
        sys.stdout.write(_line(res))
        sys.stdout.flush()
    return res


_TRAILER = re.compile(r"^##LANE (\{.*\})\s*$", re.M)


def _parse(out: str) -> tuple[int, int, dict]:
    """(tests, skipped, scarce) from a worker's output. No trailer means the worker died before
    it could bill anything — the run is a failure, never a silent skip."""
    m = _TRAILER.search(out)
    if m:
        try:
            d = json.loads(m.group(1))
        except ValueError:
            return 0, 0, {}
        return int(d.get("tests", 0)), int(d.get("skipped", 0)), {
            k: int(d.get(k, 0) or 0) for k in ("engine", "live", "seat")}
    ran = re.search(r"^Ran (\d+) tests?", out, re.M)
    sk = re.search(r"skipped=(\d+)", out)
    return (int(ran.group(1)) if ran else 0, int(sk.group(1)) if sk else 0, {})


def _line(res: Result) -> str:
    mark = "ok  " if res.ok else "FAIL"
    scarce = ""
    if res.touched_scarce:
        scarce = "  " + ",".join(f"{k}={v}" for k, v in sorted(res.scarce.items()) if int(v or 0))
    return (f"[{mark}] {res.module:<34} {res.lane:<5} {res.tests:>4} tests "
            f"{res.seconds:>6.1f}s{scarce}\n")


# --------------------------------------------------------------------------- the scheduler

def _solo_seconds(module: str, plan: Plan) -> float:
    """The measured solo cost of a module, from the lane table. Unknown is 0, which puts it last —
    an unmeasured module is in the `box` lane anyway, where order is all that matters."""
    try:
        return float((plan.lanes.get(module) or {}).get("seconds") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def schedule(modules: list, plan: Plan) -> tuple[list, list]:
    """Split into (box, light) and order each lane **longest-first**.

    The order is not cosmetic. The queue used to be alphabetical, so the two ~50 s stragglers of
    the light lane (`cli_lane`, `library_lane`) reached the back of a 12-wide pool late, and the
    module that decides the whole wall clock — `godot_lane`, ~90 s of boots — started fifth in the
    serialised lane, behind everything alphabetically younger than it. Longest-processing-time-first
    is the classic result for exactly this shape (makespan within 7/4 of optimal), and here the
    per-module cost is not a guess: it is the same measurement in `tests/lanes.json` that picks the
    lane. A schedule that started the cheap work first could finish the same number of modules and
    still leave a 90 s boot lane running after the light pool had gone home.
    """
    box = [(m, p) for (m, p) in modules if lane_of(m, plan) == "box"]
    light = [(m, p) for (m, p) in modules if lane_of(m, plan) != "box"]
    key = lambda mp: (-_solo_seconds(mp[0], plan), mp[0])       # stable, and reproducible
    return sorted(box, key=key), sorted(light, key=key)


def run(plan: Plan) -> list[Result]:
    """Two lanes. `box` is serialised in this thread — one slot for the device seat, the engines
    and the endpoint, restored across worker processes. `light` fans out over `jobs`, and shares
    the wall clock with the box lane rather than queueing behind it."""
    box, light = schedule(plan.modules, plan)
    results: list[Result] = []
    lock = threading.Lock()

    def light_worker(item: tuple[str, Path]) -> Result:
        res = run_one(*item, plan=plan)
        with lock:
            results.append(res)
        return res

    workers = 1 if plan.serial else plan.jobs
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(light_worker, item) for item in light]
        if not plan.serial:
            for m, p in box:                             # exactly one slot, held by this thread
                with lock:
                    results.append(run_one(m, p, plan))
        else:
            for f in futures:
                f.result()
            for m, p in box:
                with lock:
                    results.append(run_one(m, p, plan))
        for f in futures:
            f.result()
    results.sort(key=lambda r: r.module)
    return results


def overlap(a: Result, b: Result) -> bool:
    return min(a.ended, b.ended) > max(a.started, b.started)


def max_lane_concurrency(results: list[Result], lane: str) -> int:
    """Highest number of `lane` modules observed running at once — the number the seat invariant
    is stated in, measured on the scheduler's own run."""
    events: list[tuple[float, int]] = []
    for r in results:
        if r.lane == lane and r.ended > 0:
            events.append((r.started, 1))
            events.append((r.ended, -1))
    events.sort(key=lambda e: (e[0], e[1]))              # ends before starts at the same instant
    cur = best = 0
    for _, delta in events:
        cur += delta
        best = max(best, cur)
    return best


# --------------------------------------------------------------------------- calibration

def calibrate(plan: Plan) -> dict:
    """Measure modules one at a time and write the lane table. Serial by construction: the point
    is to find out what each module touches, and that is only knowable when nothing else runs.
    A subset run merges into the existing table — otherwise calibrating one new file would
    silently un-measure the other 37 and drop them into the serial lane."""
    plan.serial = True
    results = run(plan)
    doc = {
        "schema": 1,
        "why": ("measured lanes for scripts/parallel_tests.py — 'engine'/'live'/'seat' are counts "
                "taken by scripts/lane_probe.py inside a solo run of the module. Anything nonzero "
                "means the module competes for the one GB10 seat or the one endpoint, so it runs "
                "in the serialised `box` lane. Absent from this table = box (safe default)."),
        "host": os.uname().nodename,
        "python": sys.version.split()[0],
        "measured_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "modules": {},
    }
    if lanes_path().is_file():
        try:
            doc.update(json.loads(lanes_path().read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    doc["measured_utc"] = stamp
    doc["modules"] = dict(doc.get("modules") or {})
    for r in results:
        doc["modules"][r.module] = {
            "seconds": round(r.seconds, 2), "tests": r.tests, "measured_utc": stamp,
            **{k: int((r.scarce or {}).get(k, 0) or 0) for k in ("engine", "live", "seat")}}
    lanes_path().write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n",
                            encoding="utf-8")
    return doc


# --------------------------------------------------------------------------- cli

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="concurrent test lane for gamebuilder's suite")
    ap.add_argument("modules", nargs="*", help="module names (default: all of tests/)")
    ap.add_argument("-j", "--jobs", type=int, default=0, help="light-lane workers (default: probed)")
    ap.add_argument("--timeout", type=float, default=900.0, help="per-module seconds (default 900)")
    ap.add_argument("--serial", action="store_true", help="run everything one at a time")
    ap.add_argument("--report", action="store_true", help="print the per-module table")
    ap.add_argument("--calibrate", action="store_true", help="re-measure tests/lanes.json (serial)")
    ap.add_argument("--expect-count", type=int, default=-1,
                    help="fail unless the workers bill exactly this many tests "
                         "(default: the serial loader's own count)")
    ap.add_argument("--no-count-check", action="store_true",
                    help="skip the serial-loader count check (debug only — it is the honesty gate)")
    args = ap.parse_args(argv)

    if args.serial and not args.calibrate:
        os.execv(sys.executable, [sys.executable, "-m", "unittest", "discover",
                                 "-s", "tests", "-t", ".", "-p", "test_*.py"])

    modules = discover(args.modules)
    if not modules:
        return 2
    plan = Plan(jobs=planned_jobs(args.jobs), timeout_s=args.timeout, modules=modules,
                tests_dir=tests_dir(), lanes=load_lanes())

    if args.calibrate:
        doc = calibrate(plan)
        heavy = sorted(m for m, r in doc["modules"].items() if is_heavy(r))
        print(f"measured {len(doc['modules'])} modules → {lanes_path()}; "
              f"{len(heavy)} box: {', '.join(heavy) or 'none'}")
        return 0 if all(r["tests"] > 0 for r in doc["modules"].values()) else 1

    expect = args.expect_count
    counted: dict = {"n": -1, "err": None}

    def _count_gate() -> None:
        # The honesty gate asks the *serial* loader how many tests there are, which means importing
        # all 62 modules in this process — 10-20 s of wall clock that used to be paid before the
        # pool started anything. It is a check on the run, not an input to it, so it runs beside
        # the work: the summary still refuses to be printed until the number is known, and a run
        # that billed the wrong total still exits 1.
        try:
            counted["n"] = count_tests([m for m, _ in modules] if args.modules else None,
                                       where=tests_dir())
        except Exception as exc:                                    # noqa: BLE001 - reported below
            counted["err"] = exc

    gate = threading.Thread(target=_count_gate, daemon=True, name="gb-count-gate")
    if expect == -1 and not args.no_count_check:
        gate.start()

    unmeasured = [m for m, _ in modules if m not in plan.lanes]
    print(f"{len(modules)} modules · {plan.jobs} light workers · box lane serialised · "
          f"MemAvailable {mem_available_gib():.1f} GiB"
          + (f" · {expect} tests expected" if expect > 0 else
             " · counting tests beside the run" if expect == -1 and not args.no_count_check else "")
          + (f" · {len(unmeasured)} unmeasured (running serially: "
             f"{', '.join(m.split('.', 1)[-1] for m in unmeasured)})" if unmeasured else ""))
    t0 = time.monotonic()
    results = run(plan)
    wall = time.monotonic() - t0
    if expect == -1 and not args.no_count_check:
        gate.join()
        if counted["err"] is not None:
            print(f"FAIL: the count gate could not load the suite: {counted['err']}",
                  file=sys.stderr)
            return 1
        expect = int(counted["n"] or 0)

    failed = [r for r in results if not r.ok]
    total = sum(r.tests for r in results)
    skipped = sum(r.skipped for r in results)
    if args.report:
        base = min((r.started for r in results if r.started), default=0.0)
        print(f"\n{'module':<36}{'lane':<7}{'tests':>7}{'seconds':>9}{'solo':>8}"
              f"{'start':>8}{'end':>8}  scarce")
        for r in sorted(results, key=lambda r: -r.seconds):
            solo = _solo_seconds(r.module, plan)
            drift = "" if not solo or r.seconds <= solo * 1.6 else "~"   # table is going stale
            print(f"{r.module:<36}{r.lane:<7}{r.tests:>7}{r.seconds:>9.1f}"
                  f"{solo:>8.1f}{drift:<1}"
                  f"{max(0.0, r.started - base):>7.1f}{max(0.0, r.ended - base):>8.1f}  "
                  f"{'' if not r.touched_scarce else r.scarce}")
    if expect > 0 and total != expect:
        print(f"\nFAIL: the parallel run billed {total} tests, the serial loader counted "
              f"{expect} — a module was dropped, died silently, or did not report a count",
              file=sys.stderr)
        return 1
    liars = [r for r in results if r.lane == "light" and r.touched_scarce]
    if liars:
        print("\nFAIL: these modules ran in the parallel lane while holding the seat, an engine "
              f"or the endpoint: {', '.join(r.module for r in liars)} — tests/lanes.json is "
              f"stale, re-run --calibrate", file=sys.stderr)
        return 1
    box_peak = max_lane_concurrency(results, "box")
    if box_peak > 1:
        print(f"\nFAIL: the box lane ran {box_peak} modules at once. One GB10 seat, one endpoint: "
              f"this is the failure the lane exists to prevent", file=sys.stderr)
        return 1
    print(f"\n{len(results)} modules · {total} tests · {skipped} skipped · {len(failed)} failed "
          f"· {wall:.1f}s wall (worker-seconds {sum(r.seconds for r in results):.1f}s) · "
          f"box peak concurrency {box_peak}")
    for r in failed:
        print(r.tail, file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
