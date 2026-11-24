"""Worker entry point — run one test module under the lane probe and bill what it touched.

The parallel runner spawns this instead of `python -m unittest` so it can *measure* whether the
module took the device seat, booted an engine, or reached the inference endpoint (see
`scripts/lane_probe.py` for why guessing from source text is not good enough). Everything is
byte-for-byte the same unittest run; the only addition is the `##LANE {json}` trailer the runner
parses. It lives in `scripts/` rather than in `tests/` on purpose: the runner has to be able to
point it at a *different* tests directory (the runner's own tests drive fixture suites), and a
worker inside the package being swapped out would be swapped out with it.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lane_probe as _lane_probe                                # noqa: E402  (same directory)


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: lane_worker.py <test.module>", file=sys.stderr)
        return 2
    module = argv[0]
    _lane_probe.install()
    runner = unittest.main(module=None, argv=["gamebuilder-tests", module, "-v"], exit=False,
                           buffer=False)
    result = runner.result
    code = 0 if (result and result.wasSuccessful()) else 1
    counts = _lane_probe.snapshot()
    sys.stdout.flush()
    print("##LANE " + json.dumps({"module": module, "tests": int(getattr(result, "testsRun", 0)),
                                 "skipped": len(getattr(result, "skipped", []) or []),
                                 **counts}, sort_keys=True), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
