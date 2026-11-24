# QUEUE.md — the worker queue for agents on `gamebuilder`

`TODO.md` is the product's honest gap register (what the *system* still cannot do). This file is
different: it is the **work in flight**, the queue an agent drains. One task is `doing` at a time —
same rule the factory runs on, one session, one writer — and a task moves to `done` only when a
machine checked it, with the checking test named in the line.

## How the queue works

- After closing the task in flight, take the highest-priority `queued` entry. Never run two.
- A task is `done` when `python3 -m unittest discover -s tests -t .` is green **and** the entry
  names the test that exercises the real failure mode (AGENTS.md rule 1). No test, no done.
- A task that would break an AGENTS.md invariant goes to `blocked` with the invariant named, and
  the question asked — it does not get worked around silently.
- Keep the numbered `M-*` ids in `TODO.md` authoritative for capability status; entries here are
  slices of work, and each says which `M-*` it closes.

## doing

_(nothing in flight)_

## queued

1. **v2.0 — the harness is driven from a UI as well as from the CLI** *(epic, operator-requested)*.
   Today every control surface is a command line (`shell`, `factory`, `autopilot`, `steer`,
   `gaps`, `objective`, `host`, …). The next major version gives the operator a UI for the same
   controls, and the CLI keeps every one of its meanings — the UI is another caller of the
   existing commands, never a second implementation of them.
   Two rules decide the shape, both already in AGENTS.md: the box is **strictly headless** and
   "do not add a GUI" (so no editor windows, no viewports, nothing that needs a display on
   `spark-453b`), and a read-only screen **may not manufacture what it reports** (rule 8). The
   compliant reading: a control/read plane the operator views out-of-band (a terminal UI or a
   localhost page in the operator's own browser), whose rows come from the same objects the CLI
   prints, and whose every action maps onto an already-audited command — no UI-only path to a
   commit, a push, a rollback or a device pass.
   *Decision needed from the operator:* terminal TUI or browser-served console. Slice 1 below is
   the same in both answers, so it goes first regardless.
   → *closes*: new M-UI. *Acceptance*: a UI action cannot widen `Agent.allow_only`, cannot bypass
   `last_verify_verdict`, and the screens pass the same "may not invent its artefact" test the CLI
   screens pass (`tests/test_ui_lane.py`).

   - **S1 — one read model, one contract.** *(done: `ui/viewmodel.py` — `run_model()` returns the
    facts with an explicit `unknown`/`missing` for anything nobody measured; the test copies the
    project tree before/after and asserts the console wrote zero bytes, and that no capability probe
    spawned a process.)* `core/viewmodel.py` (or `ui/model.py`) exposing the
     run's facts — status, roadmap, gaps, objective/spine, host probe, evidence ledger,
     checkpoints, steer inbox, cost ledger — as plain data with an explicit *unknown* for anything
     nobody measured, plus a JSON schema fixture. Both front ends and the CLI print from it, so a
     fact exists in exactly one place. Tests: absence renders unknown, never zero; a screen that
     asks about a missing artefact gets `missing`, not a created file.
   - **S2 — the control plane.** *(doing: `ui/console.py` + `gamebuilder console` — actions are
     argv lists handed to `cli.main()`; `_ACTIONS` declares each one and the parity test walks
     the shared table asserting the console and the CLI give the same exit code, the same
     stdout and the same on-disk result; RISK tools have no console binding at all.)* Every UI
     action is one existing command invocation through
     `cli.main()` with the same guard/watchdog/seat path, audited in the same journal. Tests: an
     action produces the same side effects and the same log line as typing the command; a refused
     action returns the refusal, not a traceback.
   - **S3 — the front end** (TUI or localhost console, per the decision), fed by S1/S2 only.
   - **S4 — parity gate in CI**: a list-driven test that walks the CLI parser and asserts every
     subcommand is reachable from the UI or is explicitly CLI-only with a reason (the pattern
     `VisionCliTests.test_every_subcommand_is_reachable_without_becoming_a_shell_brief` already
     uses against the parser).

2. **Wire the session-class oracles** (`author`, `judge`, `vendor-decide`, `frame-review`,
   `lighting-readback`, `playtest`, `library-pull`). The four *instrument* oracles are wired
   (`core/broker_lanes.py`, `gamebuilder gaps work`); these need more than an executor — `author`
   means a role session with its `ToolScope`, and a judge means a schema-bound call whose artefact
   the ledger can re-hash. Until then they stay in `WIRED`'s complement and `gaps work --oracle
   judge` exits 2 naming them, which is the honest answer.
   → *Acceptance*: one oracle wired end-to-end with its artefact asserted in
   `tests/test_broker_executors.py`, and the refusal path kept for the rest.

3. **Calibrate the estimates the scheduler only asserts today.** `Pace.behind`, the token ration's
   tok/s and `core/learn.py`'s `Facts` are exercised with constructed numbers. Feed them from one
   real unattended run's `run_metrics.jsonl` and report the drift; a number nobody measured is a
   breach, not a pass. → *Acceptance*: a fixture capture of a live run drives the pace/ration tests.

4. **Give `judge` and `vendor-decide` a schema-bound call.** Both are declared in the oracle
   catalogue and answer `unwired`; asking must either return a strict-json verdict with an
   artefact, or keep refusing — with a test that the refusal is what the ledger records as a
   receipt, not a settle.

## done

- **Make the test suite fast enough to run constantly** — `make test` runs the suite in a process
  pool (`scripts/parallel_tests.py`, `scripts/lane_probe.py`, `scripts/lane_worker.py`,
  `tests/lanes.json`); `make test-serial` remains what "green" means. Lanes are *measured* (engine
  spawns, endpoint connects, GPU-seat acquisitions) rather than guessed from `import` lines; the
  box lane holds one module at a time so the one-GB10 seat invariant survives worker processes; a
  hung worker is killed by process group and counted; the run must bill the same test count as the
  serial loader or it fails. `tests/test_parallel_runner.py` asserts all of it.
- **Wire the broker's instrument oracles to their real lanes** (`offline-scan`, `measure`,
  `asset-audit`, `engine-verify`), with artefact-or-unknown on every path and the engine pass going
  through the harness registry. `tests/test_broker_executors.py`.
- **Land the scheduler lane** (`gaps`/`objective`/`broker`/`learn`/`budget`/`host`, three read-only
  screens, the truncated-tool-call pair, and `gamebuilder.host` in the wheel's package list).
  → *verified*: `python3 -m unittest discover -s tests -t .` green, 1165 offline tests, plus
  `tests/test_core.py::GeneratedDocsIgnoredTests`, which fails when a generated `docs/*.md` stops
  being ignored — the case that let `git add -A` sweep a machine-written `ROADMAP.md` into history.
