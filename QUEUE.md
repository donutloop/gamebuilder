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

1. **Wire the session-class oracles** (`author`, `judge`, `vendor-decide`, `frame-review`,
   `lighting-readback`, `playtest`, `library-pull`). The four *instrument* oracles are wired
   (`core/broker_lanes.py`, `gamebuilder gaps work`); these need more than an executor — `author`
   means a role session with its `ToolScope`, and a judge means a schema-bound call whose artefact
   the ledger can re-hash. Until then they stay in `WIRED`'s complement and `gaps work --oracle
   judge` exits 2 naming them, which is the honest answer.
   → *Acceptance*: one oracle wired end-to-end with its artefact asserted in
   `tests/test_broker_executors.py`, and the refusal path kept for the rest.

2. **Calibrate the estimates the scheduler only asserts today.** `Pace.behind`, the token ration's
   tok/s and `core/learn.py`'s `Facts` are exercised with constructed numbers. Feed them from one
   real unattended run's `run_metrics.jsonl` and report the drift; a number nobody measured is a
   breach, not a pass. → *Acceptance*: a fixture capture of a live run drives the pace/ration tests.

3. **Give `judge` and `vendor-decide` a schema-bound call.** Both are declared in the oracle
   catalogue and answer `unwired`; asking must either return a strict-json verdict with an
   artefact, or keep refusing — with a test that the refusal is what the ledger records as a
   receipt, not a settle.

4. **Give the cockpit a live tail of the loop.** The panel can show who holds the seat and how long,
   but it cannot yet show *what the running role is doing* — that lives in
   `ui/factory_feed.FactoryFeed`, which the cockpit does not read. The seat dial is the current proxy,
   and it is a guess about liveness rather than a fact about work. → *Acceptance*: the panel names the
   role and tool the feed last committed, with its elapsed seconds, and an idle panel is inert rather
   than animated.

5. **One panel, one project today.** Watching three candidate projects means three ports and three
   tabs. Decide whether that is the shape (a launcher that prints N URLs) or whether the panel gains a
   project switcher — and keep the token-per-launch rule either way.

## done

- **v2.0 — the harness is driven from a UI as well as from the CLI** *(epic, operator-requested)*.
  Today every control surface was a command line (`shell`, `factory`, `autopilot`, `steer`, `gaps`,
  `objective`, `host`, …). The operator now has a UI for the same controls, and the CLI keeps every
  one of its meanings — the UI is another caller of the existing commands, never a second
  implementation of them. Two rules decided the shape, both already in AGENTS.md: the box is
  **strictly headless** ("do not add a GUI" — no editor windows, no viewports, nothing needing a
  display on `spark-453b`), and a read-only screen **may not manufacture what it reports** (rule 8).
  *Decision taken:* **both**, in one architecture — the terminal console stays the keyboard seat, and
  `gamebuilder console --serve` adds a localhost cockpit in the operator's own browser. Neither is a
  second harness: both render `ui/viewmodel.py`, and both execute only the shared `ACTIONS` table
  through `cli.main()`, so the guard, the jail, the memory admission, the one device seat and the
  journal stay in front of every action. The box stays headless: no window, no display, and the page
  is one self-contained document with no CDN and no font download — which is also what makes it work
  over SSH on a Spark with no internet.
  → *closes*: new M-UI. *Acceptance*: a UI action cannot widen `Agent.allow_only`, cannot bypass
  `last_verify_verdict`, and the screens pass the same "may not invent its artefact" test the CLI
  screens pass.

  - **S1 — one read model, one contract.** *(done: `ui/viewmodel.py` — one `RunModel` for both front
    ends and the CLI, with an explicit `unknown`/`missing` for anything nobody measured; asserting
    tests copy the project tree before/after and require zero bytes written, and no capability probe
    spawned.)*
  - **S2 — the control plane.** *(done: `ui/console.py` + `gamebuilder console` — actions are argv
    lists handed to `cli.main()`; `ACTIONS` declares each one and `ParityTests` walks the real parser
    asserting every subcommand is reachable or CLI-only **with a reason**; RISK tools have no binding
    at all — `ActionTableTests.test_no_key_reaches_a_risk_tier_operation`.)*
  - **S3 — the front end.** *(done: `ui/web.py` + `gamebuilder console --serve --port N`, asserted in
    `tests/test_ui_web.py`: polling the panel changes zero bytes on a whole-tree hash; the only
    writable route is a key; the body may not carry an argv/command; two tabs get a 409 rather than
    two engine passes; loopback bind enforced by name with no `--host` flag; the token gates every
    route including `/`; the artefact drawer refuses traversal, absolute paths and a symlink that
    resolves outside the project; the `<img>` route is confined to `.gamebuilder/frames`; a frame is
    labelled **looked at** only when `review_is_current` passes on those bytes; role tokens are
    attributed to the feature row that spent them; the page ships no remote asset and no command
    vocabulary of its own.)* What it shows: the ascent (seven rungs, hollow = *nobody measured*, and
    never counted as held or failed), the seat (who holds the GB10, for how long, how many of the four
    slots are busy), the game so far (frames with their review state), the bill, and the queues — each
    panel naming the file it read, clickable into the drawer.
  - **S4 — parity gate in CI.** *(done: `ParityTests.test_every_subcommand_is_reachable_or_explained`
    walks the parser against `ACTIONS` + `CLI_ONLY`, and `test_the_console_subcommand_is_reachable_-
    without_becoming_a_shell_brief` holds the zero-config whitelist; the cockpit adds
    `test_the_state_offers_the_same_keys_the_console_answers` so neither front end can invent a verb.)*

  - **S5 — obvious, not operational.** *(the operator's words: "it should be so easy a gamer could use
    it". The first draft read that literally and drew a gamepad — `ui/web.PAD`, bindings and coordinates
    served to a drawn controller, `PadTests` all green. That was the wrong reading: a gamer does not want
    a controller drawn at them, they want to know what to press first. The pad is gone; what replaced it
    is `ui/guide.py`: `JOURNEY` (six steps from an idea to something played, each with the one command it
    runs and the artefact that proves it), `HUMAN` (what each panel is called when the reader is a person),
    `JARGON`/`PLAIN` (the words the operator surface may not use, and what to say instead). The panel opens
    as a title screen — the project's name, one question, one big button — and `d` opens the developer
    fold over the same state.)*

    Two screens, one table: the terminal's `↵` and the browser's hero button both run
    `guide.JOURNEY`, and the shared-identity test exists precisely because two wizards would mean two
    answers to "do I have a game yet". `gamebuilder new "<idea>"` is the CLI's side of the same door.
    Asserted in `GuidedFlowTests` (both files) and `VocabularyTests`: the flow asks the first unfinished
    question, completion comes from the artefact and **never** from the press, an answer is a sentence and
    not an argv, a step with no safe command names the command instead of lying, no jargon survives into
    the pre-fold page or the terminal board, the developer fold still shows the spine/claims/cost/seat and
    the file each number came from, and both vocabularies read one state.

  → *verified*: `make test` and `make test-serial` green on `spark-453b` (see the commit line), with
  `tests/test_ui_web.py` (54 tests), `tests/test_ui_console.py` (33), `tests/test_ui_lane.py` and
  `tests/test_ui_planes.py` all in the run. The honest gaps stay in `QUEUE.md` rather than becoming
  features claimed: no live tail of the running loop, and one project per panel.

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
