# AGENTS.md — rules for agents working on `gamebuilder` itself

This file is for coding agents modifying this repository. (`gamebuilder`'s own agent behaviour
lives in `gamebuilder/core/prompts.py`, which is a product artefact, not contributor notes.)

## Host and hard limits

- Single NVIDIA DGX Spark (`spark-453b`), Ubuntu 24.04, aarch64, 20 cores, GB10, 121 GiB
  unified memory. **No usable OOM-killer**: over-allocation hangs the box instead of killing the
  process. Keep `MemAvailable` ≥ 10–12 GiB under load.
- Anything heavyweight must go through `MemoryWatchdog.admission()` and run under a cgroup scope
  (`systemd-run --user --scope -p MemoryMax=…`) or `prlimit` fallback, with process-group kill and
  a byte-capped output tail (`gamebuilder/util/procs.py`).
- Strictly headless. No GUI, no editor windows, no viewports. Engine passes are
  `godot --headless` (under `xvfb-run` when GL init is needed),
  `sculta eval --strict` (the asset lane: a pure-Rust CLI, CPU-only, no viewport).
- Local model: `http://127.0.0.1:8888/v1`, model `Qwen4-35B-FP8` (tensorfold-native, `--parallel 16`,
  524 288-token window) → never exceed 4 concurrent completions (the semaphore in `llm/client.py` is
  load-bearing, not cosmetic): the server accepts 16 streams, but this box is shared with the engine
  passes and the VLM review, so the client stays at 4.
- **One GPU, three claimants.** Heavy device passes (godot boot/screenshot,
  editor, VLM frame review) take the seat in `safety/gpu.py` and never overlap each other or a live
  completion; the client reports its own in-flight completions, so the gate is not guessing. Any new
  device-spawning lane must take the seat, and the wait must stay **bounded** with a named refusal —
  an unbounded gate turns a wedged sibling into a hung factory. The asset lane (sculta) is the
  deliberate exception: it is CPU-only and never touches the GB10, so it takes no seat — `tests/test_gpu.py`
  pins that a held seat does not queue it. `tests/test_gpu.py` measures max
  observed concurrency == 1 with real threads; keep it that way.
- Runtime is **stdlib-only**. `psutil`/`rich` are optional enhancements and must stay optional.

## Non-negotiable engineering rules

1. **Nothing is "done" until a machine checked it.** Every new capability needs a test that
   exercises the real failure mode, not the happy path. `make test`
   (`python3 scripts/parallel_tests.py`) is the fast lane and `make test-serial`
   (`python3 -m unittest discover -s tests -t .`) is what "green" means; both must pass
   (1940 tests here — the ten in `tests/test_live_endpoint.py` run when the local
   endpoint answers and skip themselves when it does not; +2 more with `GAMERBUILDER_LIVE=1`).
   Measured on this box: **258s serial** and **211s wall / 263 worker-seconds** at that shape (62
   modules;
   (1902 tests then, 1926 then, 1940 then, 2160 then, 2255 then, 2272 then, 2277 then, 2282 then,
   2286 then, 2356 then,
   **2382 now** at
   **252s serial / 236s wall /
   284 worker-seconds** across **67 modules**, box peak 1 (the newest twenty-six are the 2026-12-04
   `snake_03122026` reporting batch below — four in `tests/test_autopilot.py` (the unwound loop's clock,
   a frozen clock not being allowed to invent one, the `seq` the stop caught, and the same number on
   both paths), six in `tests/test_factory_feed.py` (`RoleCloseLineHonestyTests`: the verdict clause
   surviving the budget, a cut note saying how much it dropped, the tally counting what it hid, `+1 tool`
   not `+1 tools`, and the JSON plane being clipped not sliced), four in `tests/test_factory.py` (the
   reads figure meaning one thing on the screen and in the ledger, a reads-only session still called
   reads-only, and the un-run measurement not being billed a pass in either direction), three in
   `tests/test_process_lane.py` (`PlannerBillingTests`: billed, unknown-never-zero, and an injected
   planner billing nothing), two in `tests/test_godot_project.py` (the scaffold not reporting actions it
   bound, and a genuinely deaf one being named), five in `tests/test_architecture_lane.py`
   (`BootLineTests`: a receipt never printed as the reason the gates refused, the cut not mangling the
   hint, and pointers that are doors), and two in `tests/test_activity_lane.py` (a list of names is the
   call, a list of structures is still a payload). None of the twenty-six boots an engine, takes the
   seat or holds a completion, so `tests/lanes.json` needed no re-measurement.) the thirty-eight before
   them are rule 45's self-heal lane: the livelock ledger's unresolved records and the factory's staffed measurement fixes, the architecture's autoload/system/contract carries with their receipts, the planner carrying a hand-written `godot --path . --quit` onto `godot_cli_validate` rather than refusing the work, the client's idle-stream ceiling (`kind=stalled`, retryable) with its chatty-stream mutation pair, the counted single-voice stderr filter, the named suppressed run-log floor, and `tests/test_console_lane.py` — fifteen offline tests measuring the operator's console as `light` (seat=0, engine=0, live=0, 0.6s), added to `tests/lanes.json` by subset calibration, not by editing).
   The thirty-two before them were rule 44's debug lane (seven in
   `tests/test_architecture_lane.py` and `tests/test_factory.py`: the bridged run log must hold a
   refused draft's whole validator sentence with its round number, a not-ready review its gate count and
   defects, and which of the contract's three doors opened; five in `tests/test_diag_lane.py`: the drop
   accounting survives the display cut while the body gives way, and the journal records the seat's
   answer rather than the filename's; three in `tests/test_activity_lane.py`: `expect_device_pass` is a
   claim, `box_pass` a measurement, absence neither; three in `tests/test_runlog.py::DebugFloorTests`:
   the floor counts what it swallowed and the closing block names the flag that opens it, checked
   against the real parser; two in `tests/test_autopilot.py`: a stopped feature is `■` and the closing
   block says which clock it is printing; one in `tests/test_core.py`: `res.metrics["box_pass"]` exists
   and is written both ways) — none of them boots an engine, takes the seat or holds a completion, so
   `tests/lanes.json` needed no re-measurement, and the two that could rot silently are mutation-checked:
   delete `ToolResult.metrics` and the boot ledger's seat-sampled figure falls back to the name table
   while the test dies, and print `✗` for every non-`ok` row and the interrupted-feature test dies.
   The thirty-one before them were rules 42–43, the paper lane and the
   pre-flight: nine in `tests/test_paper_lane.py` (`MarkupTests`: the shipped vocabulary row must render
   three cells, a planted `a | b\nc` in a results row may not grow a column or a line, §1's research
   questions must carry the design's own sentence plus the mapped actions and the transition's
   states/guard, a cut line must name its dropped count and the file holding the rest, §6.2 may not
   contradict §1 about registered rules, and a reporter that is not the owner is said with the owner
   named — every one mutation-checked), five in `tests/test_godot_project.py` (`ScenePreflightTests`: six heavy passes refusing
   a sceneless project with **zero boots recorded**, a traversal refused as `sandbox` before its bytes
   are asked about, a project with a real scene still reaching the engine, an unreadable scan never
   refusing, and the four main-scene regexes gone), five in `tests/test_paper_lane.py` (`MarkupTests`: the shipped vocabulary row must render three
   cells, a planted `a | b\nc` in a results row may not grow a column or a line, and §1's research
   questions must carry the design's own sentence plus the mapped actions and the transition's
   states/guard — every one mutation-checked), four in
   `tests/test_godot_project.py` (`ScaffoldHonestyTests`' recorder half — the bootstrap hands over the
   fact recorder and registers its autoload, once, leaving a project's own recorder alone; the refusal
   for an undeclared one names both doors and stays silent about an unrelated identifier), three in
   `tests/test_spec_engine.py` (`RecorderIdiomTests` compiles **the shipped `RECORDER_SNIPPET`** under
   the real 4.7.2 `--check-only` and proves the shipped `RECORDER_WRONG` does not — the only engine boots
   in the batch, in a module that was already `box`), seven in `tests/test_adr_lane.py`
   (`ContractDraftTests`: a decision rendered from the module contract validates, quotes its `verify`
   command, fills only blanks, refuses rather than pads, and opens the write gate it was refused by —
   through the real `Agent.execute_tool`, both directions), three in `tests/test_factory.py` (a QA whose
   own acceptance answer says *blocking* closes ✗ and bills `ok: false`, a healthy one still closes ✓,
   and an unanswered criterion is a failed measurement — with the reviewer's convening still decided by
   the capture, not the marker). Before them, the newest thirty-four were rule 41's, all of them offline:
   fourteen in `tests/test_architecture_lane.py` (`ModelDialectTests` on the GDScript spellings the
   validator used to die on, `FallbackAlwaysExistsTests` on the live plan producing a four-gate-ready
   fallback, the event-rule-owes-an-event pair, and the one-voice halves), six in
   `tests/test_autopilot.py` (the planner's two refusals, the instrument/registry parity, and a stopped
   feature keeping its attempts), five in `tests/test_runlog.py` (the refusal-kind parity with
   `core/circuit.py`, a `feed.warning` not filed as routine), three in `tests/test_livelock_lane.py`,
   two in `tests/test_factory.py` (the seam stop, both directions), two in `tests/test_cli_lane.py` (the
   `SystemExit(130)` hard stop closing `run.json` honestly — in-process, no extra boot), two in
   `tests/test_feed_planes.py` (the shell exit chip and its whitelist key). None boots an engine, takes
   the seat or holds a completion, so `tests/lanes.json` needed no re-measurement — and the headline
   fixes are mutation-checked, so a neutered repair, a neutered observable vocabulary, a `reported_names`
   that only reads `subject`, a disabled seam-stop exemption and an uncaught `SystemExit` each fail the
   run rather than passing quietly.
   Before them, the newest twenty-four were the paper lane
   and the architecture token-cap fix: twenty offline tests in `tests/test_paper_lane.py`
   (`rule 39`; measured `light` with `seat=0, engine=0, live=0` — `tests/lanes.json` was
   re-measured with a subset calibration, not edited) and four in
   `tests/test_architecture_lane.py` on the cap itself; neither buys a boot. Before them, fourteen
   offline tests from the eight-hour `snake`
   post-mortem (rule 9's truncation/team-share half and rule 19's digest half): eight in
   `tests/test_factory.py` driving the real supervisor with fake sessions (six on the truncated
   session — author vs measurement lane, operator stop vs timer, what may not reach the fixer's
   brief — and two on who owns the feature's minutes), three in `tests/test_factory_feed.py` on
   the operator's own close line — one of them pinning that `chips.WRITE_TOOLS` and
   `factory.MUTATING_TOOLS` are the *same* frozenset, another that a reads-only session still renders
   as one — and three in
   `tests/test_livelock_lane.py` re-running the reviewer's repeated refusal against the **real**
   project bytes. **None of the fourteen boots an engine, takes the GPU seat or holds a completion** —
   the lanes they guard were already offline-readable, so `tests/lanes.json`
   needed no re-measurement (a `light` module that starts touching the box would fail the run and say
   the table is stale); 1902 tests then, 1926 after the design-billing fix below — six offline tests
   from the design lane's asset-kind fix, five from
   the test lane's own scheduler/stub guards, and thirteen from the design-billing crash the operator
   found (design-phase rule 6): six in the cost-ledger module, two pinning the usage double to the
   real `Usage`, two for the unbound-name scan, two for the writer/logger split, and one more spawned
   CLI. None of the thirteen boots anything; the revival lane added no boots to the table — proposing is an offline read, and the only
   engine pass it can buy is the one the factory's agenda tests already pay for; the four-arm design took the causal engine module to `engine=52, seat=49`, and the
   frame-budget/censoring case — 42 frames cannot say, 60 says held, so it is two boots of the same claim
   — to `engine=55, seat=52`; no verdict may be issued from a frozen gauge or a run that stopped mid-rise
   without it; the diversity lane
   is a directory read — `tests.test_diversity_lane` measured `light`
   with `seat=0, engine=0, live=0` and 0.1s, so the table grew without the schedule changing; the
   co-movement probe cost no boots and holds no seat — `tests.test_abduction_lane` was
   re-measured `light`, and the causal engine module absorbed its pair assertion into a run it already made
   rather than buying another boot, so it still bills `engine=43, seat=40` as it did for the allocator's and
   the seed-bound cases before it; the new pure-offline `tests.test_artefact_bounds` was
   measured `light` rather than flagged — `tests/lanes.json` was re-measured, not edited),
   box peak concurrency 1 (re-taken for the instrument half — `tests/test_counterfactual_engine.py` now
   boots the real binary 33 times with the sampler's own bound and the two lying/silent-game cases in it,
   so it stays a `box` module by measurement and the calibration was re-run rather than the table being
   edited; the previous shape, 1702 at **376s serial / 283s wall / 388 worker-seconds**, was the abductive
   lane's — `tests/test_counterfactual_engine.py`
   booted 29 times and took the seat 26 with the whole outer loop in it;
   `tests/test_abduction_lane.py` is `light` because everything it asserts is offline — that is the
   lane's own promise, and a module that booted Godot would fail the run and say the table is stale.
   The counterfactual shape was 1643 at **374s serial / 288s wall / 386 worker-seconds**
   (`tests/test_counterfactual_engine.py`
   boots the real binary 24 times and takes the seat 21, so it is a `box` module by measurement and the
   calibration was re-run rather than the table being edited; `tests/test_counterfactual_lane.py` is
   `light` because its tool refusals are asserted before any engine is asked for, which is the property
   the lane itself promises. The closed-loop epistemics shape was 1560 at **327s serial / 237s wall /
   333 worker-seconds** (`tests/test_closed_loop_lane.py` takes the GPU seat in the protocol-refusal
   tests, so it is a `box` module by measurement); the invariant-lane shape was 1509 at
   **342s serial / 247s wall / 343 worker-seconds**; before that 1443 tests at
   **288s serial / 211s wall / 304 worker-seconds**, before that 1391 at 290s serial / 213s wall /
   305 worker-seconds, then 1358 at 280s serial / 200s wall / 291 worker-seconds, and originally 584s
   serial until the duplicated engine work was removed).
   The floor
   left is the serialised lane's measured **222s** — ~205 real engine boots and ten real completions
   — not the scheduler, and it is asserted as a ceiling (`box_sum < 260` in
   `tests/test_parallel_runner.py`) rather than admired. Parallelism is never bought with the seat:
   three waits were removed because they were **not what those tests were about**, and the one
   serialisation that is required stayed:
   * the two deadline tests in `tests/test_godot_lane.py` waited out the product's own 30 s test
     budget and `eval`'s flat `+ 20 s` slack — 60 s of the box lane, GPU seat held, to prove that a
     hang gets killed. They now use short budgets and assert the bound (the kill names itself, and
     the wall time must be near the ask); `godot_cli.EVAL_GRACE_S = 6.0` is that change's product
     half, measured against a 0.17-0.9 s eval boot rather than guessed;
   * `tests/test_library_lane.py` was sitting through the installer's (3, 10, 30) s retry ladder in
     two tests about receipts, not retries — `attempts=1` there, and `tests/test_toolchain.py` still
     owns the ladder;
   * `serve_forever`'s default `poll_interval=0.5` made every stub-server `shutdown()` in the suite
     cost a poll slice (~8s total; `tests.test_vision` was 6.5s of poll and 0.4s of vision) —
     `tests/net_stub.py` is now the one door, and a guard fails any module that re-grows the slow
     idiom (`StubServerHygieneTests`, both directions mutation-checked).
   Two scheduler properties came with it and are asserted in `tests/test_parallel_runner.py`: each
   lane runs **longest-first** on the measured solo cost from `tests/lanes.json` (an alphabetical
   queue started the 90 s engine module fifth and pushed the two ~50 s offline stragglers to the
   back), and the serial-loader count gate runs **beside** the pool instead of pausing before it —
   which still refuses a run that bills the wrong number, now without costing 10-20 s of wall first.
   What did **not** change is the point: a module that takes the seat, holds a completion or boots
   20+ engines is `box`, one at a time, because that is the product's own invariant expressed across
   processes — a faster suite built by overlapping two engine passes would be a suite that tests a
   box this one does not have.
   The parallel lane is not free speed: it has the same two limits as the product. A module is
   `box` (one at a time) when it **acquires the device seat even once** (`SEAT_LIMIT = 1`),
   **holds a completion** (`LIVE_LIMIT = 1`) or **boots 20+ real engines** (`ENGINE_LIMIT = 20`);
   everything else fans out across workers. Those three numbers are the whole classifier, and each
   was picked against a measurement rather than a hunch:
   * `seat` is the invariant itself — `safety/gpu.py` promises one device pass at a time *inside a
     process*, and the box lane is what keeps that promise across worker processes;
   * `live` counts `POST /v1/chat/completions` **to the configured endpoint port**, not
     connections. Every spawned CLI fires a `GET /v1/models` health probe, and counting connects
     (or refused attempts) put every offline module in the serial lane for the wrong reason —
     "parallel" became a story whenever the server was down. A test's own stub on a random port is
     not the resident model either, and is not billed;
   * `engine` is a *count*, so a `--version` probe or the fake forma in `tests/fakes` (a handful of
     spawns) stays light while a lane booting the real binary twenty times does not. `tests/test_parallel_runner.py` holds the contract: the box lane never
   overlaps, the light lane really fans out, a hung module is killed by process group and counted
   as a failure, a module that dies before billing anything is not a skip, two workers never share
   a `TMPDIR` — and that scratch root is never inside the repo, because an ignored `build/` broke the
   git lane — and a `light` module that turns out to hold the seat, an engine or the endpoint fails
   the run and says the table is stale. Re-run
   `make calibrate` when a module starts touching the box (about 9 min, serial by construction).
   If a test needs the seat, it goes in the box lane by measurement, not by a flag you can forget.
   The scheduler lane is `tests/test_gap_lane.py` (the ledger's honesty), `test_objective_lane.py`
   (measured-or-unknown, and the ratchet), `test_broker_lane.py` (ordering, no-repeat, bounded waits),
   `test_learn_lane.py` (work derived from measurements only), `test_budget_lane.py`,
   `test_host_lane.py`, and `tests/test_broker_executors.py::SchedulerWorkLaneTests` for the oracle lane itself (the three scheduler screens lost their CLI tests along with the cockpit).
   `tests/test_godot_project.py` is the engine-free half of the Godot lane (scanner, parser,
   settings writer) and `tests/test_godot_lane.py` is the half that boots the real 4.7.2 arm64
   binary — a template that does not parse fails there, not in production. Live-endpoint tests are gated behind
   `GAMERBUILDER_LIVE=1` so the suite still runs offline. `tests/test_cli_lane.py` is the only file
   that spawns the real shipped command (`gamebuilder
   shell`, `gamebuilder factory`, `gamebuilder autopilot`, `gamebuilder vision`, `gamebuilder
   evidence`-shaped lane, `acceptance`-shaped lane and the snapshot lane) against a stub
   endpoint (`gamebuilder godot`'s own CLI tests are in `tests/test_godot_lane.py`, next to the
   lane they exercise). The operator's
   own command line used to be the untested corner where an API-drift bug
   (`Agent.run(on_event=…)`, a kwarg that never existed) and a `NameError` in the autopilot banner
   reached a human instead of CI. `tests/test_factory_feed.py` is the equivalent net for the
   unattended lanes' output, and `tests/test_steer.py` the live input lane that posts to a running
   loop. `tests/test_process_lane.py` is the net for the scheduling lane (shared brief, pre-QA gate,
   role skips, lessons, cost ledger) and it drives a **real** fixture project rather than a stub, since
   the offline scanner *is* that gate's oracle — stubbing it would test the stub. `tests/test_library_lane.py` is the net for the borrowed-art lane and
   `tests/fakes/patch_api.py` is its contract mirror of the published asset API — captured from the
   live endpoint on this box, including the habits that hurt (a 403 `sign_in_required` where a 404
   would be convenient, an HTML landing page served under a `.glb` name, a catalogue that overstates
   its triangles); `GB_LIVE_ASSET_LIBRARY=1` re-runs the same expectations against the real service,
   which is what keeps the fake honest. A subcommand missing from `cli.main()`'s zero-config whitelist is
   silently re-routed to `gamebuilder shell <word>` — the whitelist is checked against the real
   parser, not by eye (`VisionCliTests.test_every_subcommand_is_reachable_without_becoming_a_shell_brief`).
2. **Guard rails are security-relevant.** `WorkspaceJail` must reject traversal, absolute paths,
   symlink escapes and sibling-prefix escapes (see `tests/test_core.JailTests`). Guard decisions
   return `Decision`; raise with `guard.require(...)`. The permission model is asserted in
   `tests/test_core.PermissionDefaultTests` — change the prose and the code together:
   * an interactive session is **full-permission**: `safety.auto_approve` defaults to `True`, so
     headless engine passes (godot validate/import/test/screenshot, sculta
     generate) never stall waiting for a `y`;
   * the shipped harness runs with the shell lane on — `safety.allow_shell` defaults to `True`
     for the config object — while the `Guard` **class** still defaults to `False`, and the
     deny-list (`rm -rf ~`, `mkfs`, force-push, forks, `curl | sh`, …) is applied either way;
   * RISK-tier tools are **never automatic** and there is deliberately no config knob for them;
   * the jail, watchdog admission and the evidence gate refuse regardless of any permission
     setting — those are refusals, not prompts.
3. **A tool call must never crash the loop.** Raise `ToolError(kind=…, hint=…)`; the registry turns
   it into a `ToolResult` the model can act on. Hints must name the fix — the model reads them. Two
   ways this used to leak, both caught by running the real factory rather than the fakes, both now
   asserted in `tests/test_core.py`:
   * **A failure with no text is not a failure.** The engine lanes build their diagnostics into
     `ToolResult.content` and leave `error` empty, but the message the model is handed is built from
     `error` — so a red `godot_cli_validate` arrived as `[godot-validate] ` with an empty body. The
     author called it again verbatim, and the circuit breaker halted the session for "the same error
     twice" while both fingerprints had been computed from nothing at all. `ToolResult.failure` reads
     `error` *or* `content` (`FailureVisibilityTests`), and the breaker fingerprints the same string,
     so two different diagnoses are no longer one "same error".
   * **A guard refusing is a decision, not a crash.** A `SafetyViolation` fell into the registry's
     `except Exception`, so the operator's feed printed a Python traceback for the sandbox working
     correctly and the model was told "internal tool failure; try a different approach" for a refusal
     whose own sentence named the fix (`Godot passes must use --headless`). Refusals come back as
     `kind=refused` with the reason as the instruction and no traceback in `meta`.
   * **An unread file is not editable, and being told so is not a broken box.** `Agent._blind_edit`
     refuses `fs_edit` on a path this session has never seen (`kind=read-first`, hint naming the
     `fs_read` that unlocks it); reading it — or writing it yourself — unlocks the edit, and a path
     that does not exist gets the tool's own `not-found` rather than an unhirable "go read it". The
     gate is friction, not safety, so it is a knob (`safety.read_before_edit`, GB_READ_BEFORE_EDIT=0)
     unlike the jail, the watchdog and the evidence gate. And because the same-error halt exists for a
     box that keeps breaking, `circuit.REFUSAL_KINDS` are counted separately and stop only at
     `max_refusal_repeats`: halting a healthy feature because a guard said "no" twice is the sandbox
     switching the loop off, while a session hammering one refused call forever is its own wedge and
     does still stop. `tests/test_core.py::ReadBeforeEditTests` holds both halves (mutation-checked:
     neuter the gate and it fails).
4. **Whole-project rollback is reversible, never merely destructive** (`git_checkpoint` /
   `git_checkpoints` / `git_rollback`, `gamebuilder snapshot`). A checkpoint builds a commit object in a
   **scratch `GIT_INDEX_FILE`** (never the operator's index, never HEAD — both asserted against a real
   git), which is what lets it capture *untracked* files: the `git stash` gap that loses exactly the new
   scripts and downloaded assets a bad run leaves behind. Rollback restores with
   `git read-tree -u --reset <sha>` (HEAD unmoved; `reset --hard` / `clean -fd` stay guard-blocked and
   this lane must not be a way around them), only ever to an id **recorded in
   `.gamebuilder/checkpoints.jsonl`**, and it checkpoints the current state *first* so the revert has its
   own undo. Files created after the checkpoint are reported, not deleted, unless `remove_new`; and
   `.gamebuilder/**` is neither snapshot material nor deletion material — the loop may never eat its own
   receipts. `git_rollback` is `Tier.RISK`: never auto-approved, so an unattended loop reverts only
   through its own audited lane. `tests/test_snapshots.py` + `SnapshotCliTests` hold all of this.
5. **Verify tools are the honesty boundary.** Do not add a commit path that bypasses
   `last_verify_verdict`. Zero tests passing is *not* green; a `--headless --quit` exit code alone
   is *not* proof (it misses unreferenced scripts — hence the lint pass in `godot_cli.validate`).
   A visual claim is not proof either: a screenshot only counts once `vision_inspect` has critiqued
   **those bytes** (sha256 + mtime must match the review artefact), and a review that says
   `blank`/`severity=blocking` refuses at *every* quality bar. Never let a frame's existence stand
   in for having looked at it — a 400 KiB black screen passes a byte-size gate happily.
   Evidence is captured **by the lane that ran the pass**, never transcribed afterwards
   (`core/evidence.py`): the Agent hashes the engine log at verify time, the factory appends the
   claim before it commits and binds the sha after, and a record whose artefact is missing, never
   existed, or drifted is a refusal (`evidence ledger: …`), not a warning. If you are tempted to
   build a commit path that takes an `evidence` string from the model, you are rebuilding the hole.
6. **Parse engine output, don't grep it.** Engine-internal C++ diagnostics are not project errors
   (`godot_log.py` filters by project path). Fingerprint stability is what the circuit breaker
   depends on.
7. **One project, one answer.** `load_config(workspace=…)` resolves the workspace *before* the
   config files are merged, and an explicit argument beats `GB_WORKSPACE`/`GB_PROJECT` (naming the
   override rather than swallowing it). The jail, the journal, the docs, the evidence ledger and the
   checkpoint file are all rooted at that one answer: env applied last used to leave the jail around
   the directory the caller named while `cfg.paths.workspace` stayed on the env var's project — reads
   and writes on two different games, discovered only by a `FileNotFoundError` in a display line.
   `tests.test_core.WorkspacePrecedenceTests` asserts argument-over-env, jail/journal agreement and
   the named override.
8. **A read-only command may not manufacture the thing it reports on.** `gamebuilder status` seeded
   an "(untitled) / (brief pending)" `docs/GDD.md` into any project it was pointed at (every
   `Harness.build` prepares an `Agent`) and then printed `GDD ok` about the file it had just
   invented. `Agent.prepare` seeds only when a real brief exists; diagnostics report `GDD missing`
   when nothing wrote it. Same principle as the evidence gate: a display line states facts, and it
   may not raise on its own account either — `/brief` used to take the shell down over a `stat()` of
   a path that was never written.

## The unattended loop (`autodiscovery`) — invariants not to break

`gamebuilder factory "<seed>"` is the product: one seed in, then an unattended team that never
stops. It is the part of the system most able to burn a GPU and fill a repo with fiction, so:

1. **Sessions are disposable and sequential.** One role session at a time, ever — asserted by
   `GameFactory.max_concurrent_sessions == 1`, because an engine pass and an inference stream
   already contend for the one GB10. Never wire concurrency into the team.
2. **Roles are capability-scoped, and the scope is a data structure, not a paragraph.** A role is
   handed a `ToolScope` over the registry (`Agent.allow_only`, enforced in `execute_tool` as
   `kind=role-scope`): the schemas on the wire, the tool catalogue in the system prompt and every
   dispatch go through it, so a role cannot see, be told about, or call another role's tools — QA
   physically cannot edit what it judges, the artist has no `fs_edit`, the implementer holds
   `godot_cli_test` so it can run the `tests/test_*.gd` files it just authored (withholding it meant
   a brand-new test was first executed in QA's session, so a typo in a *test* arrived as a gameplay
   failure and was bought with a rework round: three sessions, three engine passes), and **no role
   may commit or push** (`tests/test_factory.py`). Running is not certifying — see rule 3 for why
   that grant cannot launder a verdict. The prose is held to the same rule as the schemas, because a
   name in front of a model is an option in front of a model: briefing units that order a call the
   role cannot make are dropped (`prompts.for_role`), a withheld tool's name is scrubbed even out of
   another tool's own description (`prompts.scrub`), and `Role.deny` exists so a brief may name a
   missing tool **only** where somebody decided to withhold it. The hole this closes: the reviewer's
   brief told it to call `godot_cli_inspect`, the toolkit did not contain it, and every feature paid
   a turn and a `✗ … [role-scope] 0.0s` log line for a call that could never work — while the shared
   briefing ordered all five roles to run the verify pass, the test lane and `git_milestone`, none of
   which any role holds (`tests/test_tool_scope.py` asserts all of it, against the whole shipped tool
   table). A repeated identical refusal is one feed line, not ten — and the set of kinds that counts as
   a refusal is `core/circuit.py`'s, imported by the feed rather than restated (`feed.REFUSAL_KINDS`),
   because when `read-first` went into the breaker and not into the screen, the gate printed the same red
   line eight times per session;
   the count still lands in the role's close line and every event stays on the JSON plane.
3. **The commit is the factory's act.** Evidence is QA's machine-captured verdict, never the
   author's summary; the reviewer's `changes` (strict json_schema) stops a commit — and so does the
   reviewer's *silence*. A dead endpoint, an exception or prose instead of JSON must never read as
   `approve` (`ReviewerConsentTests`): refusing costs a feature, approving on nothing ships a lie
   with a sha on it. There is no fail-open path out of a review that was asked for. The engineer may
   run the test lane over its own work and still decides nothing by it: `_run_feature_rounds` takes a
   capture only from a run whose role is `qa` (`r.role == "qa" and r.verify_tool`), so an author's
   green — or red — reaches neither the bar, nor the evidence ledger, nor the sha
   (`AuthorSelfTestLaneTests`, both directions). The half that would actually launder a verdict stays
   withheld from the author: no `godot_cli_screenshot`, no `vision_inspect` — a self-captured,
   self-reviewed frame is the hole, not the test lane (`AuthorSelfTestScopeTests`).
4. **A feature is done only with a sha + a captured verdict.** Same-error repeats halt the loop
   (a broken box); different failures back off and try the next feature. Do not turn that into
   "retry forever" or "halt on any streak" — both were wrong in earlier drafts. The plan's own
   acceptance criteria are part of that verdict (`core/acceptance.py`, strict json_schema): asked
   while QA's capture is hot, written to `.gamebuilder/acceptance/<feature>.json`, hashed into the
   evidence record, and read back by the quality bar. A `met: true` with an empty `evidence` is not
   credited, and a report whose criterion fingerprint no longer matches the ledger is stale — not
   convenient. A feature with *no* agreed criteria is not blocked by this gate; "nothing was agreed"
   and "everything passed" are different claims.
   An approving review ends the review: the round loop must not fall through into another full
   round, or `review_rounds: 1` silently means "run the whole team twice" (asserted in
   `test_an_approving_reviewer_does_not_run_the_team_twice`).
5. **Push stays opt-in and plain-only.** `safety.allow_push` (CLI `--push`) opens one audited door;
   force/tag/mirror/`-u` push is refused unconditionally and the shell lane's `git push` deny rule
   stays armed either way (`Guard._push_policy`).
6. **The quality bar (`core/quality.py`) refuses with named breaches.** `slice` gates honesty
   (green verify, real test tally, no unfinished-code markers, asset provenance); `aaa` adds
   fps/frame-time/draw-call/frame gates. Absence of a measurement is a breach, never a pass.
7. **The run must be watchable, and that is a tested property.** `Agent` emits `tool_start` *and*
   `tool_end`, `feed.FactoryFeed` turns those into one live line naming the role and the
   tool holding the box, and every committed line carries the clock — a minutes-long engine pass and
   a wedged run may not look the same. The feed is a sink: it never raises into the loop, it starts
   no thread past its role, and off a TTY it emits no escapes at all
   (`tests/test_factory_feed.py`, `tests/test_cli_lane.UnattendedLaneEndToEndTests`).
   The role's closing tally (`✓ engineer 13t 21c 7m00s · fs_read×10 · fs_write×3`) is a six-tool
   budget, and **the cut may never be taken in first-seen order**: `feed._tally_locked` shows the
   tools that leave the project different first, then the rest. On the eight-hour `snake` run the
   engineer called `fs_write` three times and the close line printed
   `roadmap_status · fs_ls · fs_read×10 · docs_read×2 · shell_run×3 · fs_edit` — the writes were
   seventh by arrival and fell off, so the one line the operator reads to answer "what did it
   change?" could not say it (`RoleCloseLineTallyTests`, and the mutation pair that a reads-only
   session still looks like one). The writing vocabulary is `chips.WRITE_TOOLS`, which
   `factory.MUTATING_TOOLS` *imports* rather than restates: the screen and the supervisor must not
   keep two answers to "did this session change the project?".
8. **A run that builds forever must be steerable while it runs** (`core/steer.py`,
   the terminal input lane), and the lane has two rules that are not negotiable. Input is posted to
   `.gamebuilder/steer.jsonl` and taken by the **loop** at seams it already has — the feature
   boundary, each role's opening brief, and between turns through the `Agent.run(steering=…)` seam
   that existed un-wired for exactly this — and delivery is receipted
   (`.gamebuilder/steer.jsonl.delivered`) so a note is heard **once** by one role; two seams draining
   one note means the model hears it twice, which reads as an operator shouting. And guidance is
   **data, not permission**: notes are framed as guidance in the brief, `--extend` credit is clamped
   per note and capped per feature, and a note reading "you may commit now" must leave
   `Agent.allow_only` untouched (`tests/test_steer.py` asserts that literally, plus exactly-once
   delivery, ordering, the per-turn cap, and that a broken inbox degrades to "keep building"
   rather than stopping a healthy feature). Ctrl-C, `--json-lines` and the `AUTOSTOP` file keep
   their old meanings; this door is additive.
9. **The budget is time, not turns.** `Agent.run(max_turns=0)`, `Policy.max_turns=0` and
   `Role.turns=0` are the shipped defaults: a session iterates until the model stops calling tools.
   A turn is a request, not a unit of work, and stopping on a count stops the wrong thing — the
   honest governors are the feature's wall clock, the tool-call ceiling, same-error repeats and the
   same file rewritten twelve times (`core/circuit.py`). A cap is opt-in (`--turns`, `--max-turns`,
   `GB_MAX_TURNS`, `max_turns_per_feature`) and when one truncates a run it must say so
   (`turn cap reached after N turns — work is incomplete`) — silent truncation is what made an
   unfinished feature look finished. `steer --extend` therefore only means anything on a run that
   asked for a cap; do not reintroduce a default ceiling to make it look useful.
   **The time budget truncating a session is the same failure and must be said the same way**
   (`RoleRun.truncated`, `factory._run_role`, `TruncatedSessionTests`). `Agent.run` returns
   `aborted=True` with **no** `error` when the per-role timer fires, so `ok = not run.note` was
   true and the ledger billed a killed session a success: on `Workspace/snake` (2026-12-02, 8 h, 15
   features, 39M tokens, **0 commits**, twenty byte-identical 4332-byte grey PNGs in
   `.gamebuilder/frames/`), **25 of 34 engineer sessions were billed `ok: true` having made zero
   tool calls that write a file, and 18 of them died at exactly 420 s** with the model still
   streaming — the last thing in one session record is a 4000-character plan to write `snake.gd`,
   `game.gd`, the collision system and the tests, and no `fs_write` was ever dispatched. A
   truncation now names itself (`ran out of its 420s budget mid-session at 10 turns / 20 calls
   (20 reads, 0 writes) — nothing was written, so this feature is NOT implemented`), closes the
   role `✗`, bills `ok: false`, lands in `out.flags`, and is booked as a `session-truncated` lesson
   so the next session of that role is told to write before it reads. Four halves the tests pin: the
   clause may only be said when the calls say so (a truncated author that wrote two files gets
   `the work is incomplete`, never `nothing was written` — absence is an accusation only when it was
   measured); it belongs to an **authoring** role only — a cut-off QA/reviewer is told
   `the measurement stopped before it was complete — there is no captured verdict to believe`,
   because accusing a judge of not editing files it is forbidden to touch is a new lie wearing an
   honesty fix's clothes (`AUTHOR_ROLES`, `test_a_cut_off_measurement_is_not_accused_of_writing_nothing`);
   the sentence is a field of its own (`RoleRun.truncation`), never more text in `RoleRun.note`,
   which `_rework_brief` and the livelock ledger reuse as *the reviewer's diagnosis* — the fixer's
   brief must not acquire "the reviewer ran out of time" as a work item
   (`test_a_truncated_reviewer_does_not_make_its_clock_the_fixers_task`); and **a person's stop is not
   a truncation** — `ap.abort`/AUTOSTOP set the same event the timer sets, so `_operator_stopping(ap)`
   decides whose ending is reported, in both directions.
   **A role that measured "no" may not close `✓`** (`RoleRun.acceptance_refusal`). `ok` on a role
   session has never meant "the feature is fine" — QA writes nothing and the reviewer decides nothing —
   but it did stop meaning "nothing in this session's measurement says the feature is unready". On
   `Workspace/snake_03122026` both QA sessions on `initialize-godot-project-and-scene` closed
   `✓ qa 11t 15c 2m40s · acceptance · 0/1 met · 1 blocking`, and the cost ledger filed `ok: true` beside
   that note. The gate did its job (nothing shipped, `git.commits == []`); the *screen* and the *ledger*
   were the liars, and an operator reading either at 04:00 would have kept waiting for a feature that
   was already dead. So: `_acceptance_review` stores `acceptance_breaches(rep, expected)` — the **same
   renderer the bar reads**, not a second opinion — in its own field (not `note`, which
   `_rework_brief` reuses as the reviewer's diagnosis), and the marker, the `run_metrics.jsonl` role row
   and `out.flags` all consult it. The tally line stays the tally (`acceptance · 0/1 met`); the reason
   rides on it as `because …`, one label per fact (rule 20). `tests/test_factory.py::AcceptanceGateTests`
   holds both directions: a blocking defect and an unanswered criterion each close `✗` with the reason in
   the ledger `note`, and a feature whose criteria were all met with evidence still closes `✓` — a marker
   that goes red on healthy work is noise, and noise is read as "nothing is wrong" by everybody.
   **The feature's clock is divided by the sessions that run, not by the roster**
   (`GameFactory._team_share`, `BudgetShareTests`). `_run_role` used to compute
   `minutes_per_feature * 60 / len(self.roles)` — five — while `role_skips()` was *not convening* the
   designer (spec already machine-complete) and the artist (no art promised): the two skipped roles'
   minutes evaporated and the three sessions that worked each got 420 s instead of 700 s, which is
   precisely the ceiling those engineer sessions died under. Skipping a role must buy the remaining
   sessions time; it may not burn it. `release` is the commit lane and is in no one's share.
   Four more contracts came from watching the real thing rather than the fakes, and each is asserted:
   **one writer per line** (a `logging.warning` that lands midway through the volatile line is
   unreadable — the feed clears, commits, repaints); **one voice per fact** (the client logs the
   retry at WARNING only when no UI is listening, otherwise the same sentence appears twice in two
   wordings); **a retry reason expires** (`↻ retry 4/4 in 7s` painted for two minutes is a fact
   about thirty seconds ago answering "is it hung?" confidently and wrongly); **free RAM is news or
   it is wallpaper** (it appears near the watchdog floor, not always). The timeline row and the
   summary row come from one renderer (`outcome_row`), and the costs they print are the **team's**,
   billed in `_feature_pipeline`/`_run_role` rather than on the success path — a feature that burned
   four role sessions and then failed must not report `0t 0c 0s`.
10. **AAA is two measured things, never a mood** (`core/art_direction.py`, `core/assets.py`,
    `tools/art.py`, `gamebuilder art` / `gamebuilder assets`). A look target that cannot be enforced is
    *refused* — a 1:1 key-to-fill ratio, a palette of words, or a missing frame target come back as
    `[bible-invalid]` naming the field, because an unmeasurable target launders a subjective verdict
    into a gate. `docs/ART_BIBLE.md` is generated from `.gamebuilder/art_bible.json` (never hand
    -written) so the human doc cannot drift from the machine truth. A visual verdict is stamped with
    the frame's sha256 **and** the target's fingerprint (`vision.target_stamp`); changing the palette
    invalidates every prior review, exactly as re-capturing a frame does. The art budget is read out of
    the files — GLB accessor tables, PNG/JPEG/WebP/BMP/TGA headers, OBJ face lists — and an asset that
    cannot be parsed is a breach, never a zero (`tests/test_assets.py` pins the byte order and the
    `BIN\0` chunk tag, both of which were wrong the first time). At the `aaa` bar, `asset-budget`,
    `asset-hygiene` and the four `look-target-*` gates are breaches on absence; the frame numbers come
    from the bible's `perf` when it has them, so nobody ships to a budget nobody chose. What remains
    out of reach on one GB10 (mocap, scanned/4K PBR assets, baked GI farms) stays in `TODO.md` as
    unreachable, not as pending.
11. **Lighting is authored through the engine and then believed only after a read-back**
    (`templates/godot/gb_env.gd`, `godot_cli_environment`, `gamebuilder godot light [--apply]`,
    `ArtBible.lighting_plan()`). The bible's prose becomes engine properties — tonemapper, glow/SSAO/
    SSR, sky, ambient tint from the palette's darkest entry, colour grade, and a key/fill/rim rig whose
    fill energy *is* the key:fill ratio — then the saved file is re-read in a second engine pass and
    anything the engine would not hold is reported as a `mismatch`, which fails the `aaa` gate
    (`lighting-in-scene`) even with every test green. Never reduce this to "the tool ran": the report
    must come from the file on disk, and `.gamebuilder/env/<scene>.json` only counts if it was captured
    during the feature being gated (same currency rule as frame reviews and acceptance reports).
    Enum properties are resolved by name against the build's own `hint_string`, so `ACES` is index 3
    *because 4.7 says so* — a hardcoded 3 and a silent `set()` no-op are both ways a scene ships unlit
    while every call reported success (`tests/test_lighting_lane.py` pins both).
12. **A material is PBR when the file says so, and the loop can author that file**
    (`core/textures.py`, `core/glb_textures.py`, `sculta_generate(textured=true, material_kind=…)`,
    `tests/test_texture_lane.py`). `core/assets.py` counts a material as textured-PBR only if the
    `.glb`'s own material block carries `baseColorTexture`/`metallicRoughnessTexture` (or occlusion)
    plus a normal map — factors are a greybox with a file size attached, and the bar was asking for
    more than the asset lane could produce until this existed. Sculta's `mat()` is *factors only* —
    the pipe language has no image-binding op — so `core/glb_textures.py` binds the synthesised maps
    into the GLB's JSON chunk afterwards, the same bytes any exporter would have written, with the
    colour spaces **baked into the slot** (baseColor sRGB, ORM/normal linear data by glTF spec —
    the two PBR textures live *inside* `pbrMetallicRoughness`, where the audit reads them; a
    top-level `baseColorTexture` is invisible to it). The maps are stdlib PNGs: **tileable**
    (the value-noise lattice wraps at its period, and the normal map is checked at the *border*
    texels — clamping is invisible in the interior), never constant, ORM packed as glTF's
    occlusion/roughness/metallic, and the injector *reports* what landed where, because a normal map
    left in sRGB is a lighting bug the material block never mentions. It refuses — named, never a
    silent skip — on a non-GLB, a non-PNG map, or geometry with no `TEXCOORD_0` (a texture there
    samples one texel: flat colour with a file size attached). Two rules this lane keeps honest:
    colours come from the art bible (a tool with its own taste makes every generated game the same
    slate grey), and generation is deterministic per seed so a re-run is reviewable rather than a
    roulette spin.
13. **Game feel is measured by an instrumented playtest, and `unevidenced` is never `pass`**
    (`templates/godot/gb_playtest.gd`, `templates/godot/gb_feel.gd`, `core/feel.py`,
    `godot_cli_playtest`, `gamebuilder godot playtest`). The lane presses the project's own mapped
    actions through `Input`, pumps frames, and samples `Engine.get_process_frames()/get_physics_frames()`,
    `Engine.time_scale`, `SceneTree.is_paused()` and the camera's per-frame delta — so the art bible's
    `feel` numbers (hit_stop_ms, sfx_per_player_action, shake_amplitude_max) are checked instead of
    admired. Three invariants: (a) **sound is only half observable headless** — the run uses the **Dummy**
    audio driver (`AudioServer.get_driver_name()`), where `AudioStreamPlayer.playing` *does* flip true
    for a stream's length while nothing is mixed (measured on 4.7.2 arm64: 9 of 30 frames for a 50 ms
    clip). A play edge proves `play()` was called, not that an action had the right sound, so the
    evidence is the game's own `GBFeel.sfx(...)` and its absence is `unevidenced`, never passed; (b) artefacts
    (`.gamebuilder/playtest/<scene>.json`) carry the same currency rule as frame reviews and lighting
    read-backs — a playtest from an earlier feature is *not* evidence about this one; (c) a check that
    passes on a game that implements nothing is not a check: `tests/test_playtest_lane.py` keeps a
    feel-less fixture alongside the feel-full one precisely so the lane cannot go soft.
14. **Borrowed art is believed through a receipt, never through a listing**
    (`core/library.py`, `tools/library.py`, `gamebuilder assets search|vendor|library`,
    `tests/test_library_lane.py`). The open toolbox (~59k CC0/CC-BY models, sprites, materials, HDRI,
    audio) is reachable over a public API; what makes that usable rather than licence debt is that
    **the file is the measurement**: the licence must be on `cfg.library.licenses`, an attribution duty
    must have its credit line in `docs/CREDITS.md`, the declared sha256 *and* the magic bytes must
    match, and the record's own `facts` (triangles, texture px) are re-measured from the bytes with
    `core/assets.audit_assets`. Every refusal **deletes what it downloaded** — the failure guarded is
    the half-vendored asset sitting in the project until some later commit sweeps it in — and
    `library_state()` re-hashes the files at commit time (same currency rule as frame reviews), so a
    vendored file edited afterwards is drift. Three rules the live endpoint taught, each asserted:
    the unit is a **variant, not a file** (a material without its normal map is not a material);
    **cheapest is worst** — ranking candidates by size ascending used to hand back the decimated
    `preview` GLB while still printing the catalogue's headline triangle count, so variant fidelity is
    ranked first and a preview is *refused* at the `aaa` bar rather than taken because it was small;
    and the download cache keys on the **URL**, because two materials both called `texture.png` are not
    each other's swapped mirror. Library prose is data — titles/tags/creators are the API's own
    `untrusted_fields` and must never move `Agent.allow_only` (`test_library_prose_cannot_widen_a_role`).
    Search and file URLs are public; a sign-in-gated download is `kind=auth` naming
    `GB_ASSET_LIBRARY_TOKEN`, never a fabricated "no such asset". `install --only asset-library` has no
    binary: it probes `/health` and caches the allowlist's licence texts, and `make doctor`'s row comes
    from that stamp — which **expires**, and which must not green a row for a `base_url` it never probed
    (`caps.LIBRARY_STAMP_MAX_AGE_S`; `CapabilityStampTests` holds both). Never wire the library into a
    commit path that takes an evidence string from the model: the receipt is written by the lane that
    pulled the bytes, and the bar reads the files.

15. **The team reads the project once, is convened from data, and bills itself**
    (`core/blackboard.py`, `core/lessons.py`, `core/metrics.py`, `tests/test_process_lane.py`). Five
    disposable sessions per feature used to start with the same handful of tool calls — read
    `docs/STATE.md`, read the git log, list the project, ask what the input map holds — because each
    session was amnesiac and nothing handed the answers over. Five governors close that, and each is
    a *cost* governor: they remove sessions, engine passes and tokens, and none of them can remove a
    gate (four are opt-out on the CLI: `--no-shared-brief`, `--no-precheck`, `--no-lessons`,
    `--no-cost-ledger`; the fifth has no flag because it adds nothing to switch off — see below).

    * **One read, five roles.** `Blackboard.pack(feature)` reads the project offline
      (`godot_project.scan_project` — no engine, no GPU seat, no tokens) plus `docs/STATE.md`, the
      commit list read while the release lane is already open, the ledger, the last evidence record
      and the gates `QualityBar.demands()` will score. It is byte-identical for every role in the
      feature (cached on a content fingerprint, so the engineer's own edits move the key and a rework
      round re-reads), and it is fenced as *data that grants nothing*. Any section it could not read
      goes to `ContextPack.missing` **and** into the brief as "read this yourself" — a silently omitted
      fact reads exactly like a false one. Tool names the reading role does not hold are scrubbed by
      `prompts.scrub_names`, the same rule `core/prompts.py` holds every other piece of prose to.
    * **The cheapest oracle goes first.** Before QA is allowed to take the device seat, the factory
      runs the engine-free scan itself (`_precheck_before_qa`). A missing `[ext_resource]` target is
      the case it exists for: a boot pass exits 0 on it (AGENTS.md), so paying five engine passes to
      learn what a file read already knew was the most expensive way to be informed. Two rules keep it
      inside the honesty discipline, and both are asserted: it may buy a **named repair pass** (the
      engineer is handed the exact `file:line` + hint, bounded by
      `autopilot.repair_passes_per_feature`) and it may **refuse a commit** (`_structural_blockers`
      vetoes before the bar — the loop may not disbelieve its own instrument the way it may not
      disbelieve a vanished log). It may do nothing else: it never makes a feature pass, QA still runs
      in the same round, and with no `project.godot` to scan the gate does not exist, because "there
      is no project yet" is not "the project is broken".
    * **Nobody is convened for a session with nothing to measure.** `role_skips()` spares the
      **designer** only when the spec is machine-complete (≥1 criterion, a verify command named,
      real detail, and a look target on disk for anything visual — so the visual gates cannot be
      stranded). The **reviewer** is spared only by `_review_is_wasted()`: QA's *captured* record
      exited non-zero or holds failing tests, and a review can only ever add a refusal the bar is
      already making. Prose never skips anybody (a red sentence over a green capture still convenes
      it), and a QA that captured nothing cannot skip anyone either — that path would be a fail-open
      wearing an optimisation's clothes. Every skip is announced on the feed, put in `out.flags`, and
      written to the cost ledger with its reason.
    * **The reviewer's diff includes the files nobody has committed yet.** Plain `git diff` compares
      index with worktree, so a feature whose work is *new files* — every feature that adds a script,
      and the first feature of a project outright — presented `(no changes)`, and the reviewer refused
      the commit for having changed nothing while the engineer was holding the files that proved
      otherwise (`git_diff` now expands untracked paths with `--untracked-files=all`, drops the loop's
      own `.gamebuilder/`/`.qabuilder/` bookkeeping and the engine's `.godot/` cache, and says out loud
      that an empty diff here means a new project, not an empty change — `tests/test_snapshots.py
      DiffEvidenceTests`). The pack names the artefact paths QA's claim was hashed from and the path of
      the last acceptance answer for the same reason: on a live run the reviewer spent eight tool calls
      *looking for* files the supervisor could have pointed at.
    * **The fix pass is handed the diagnosis, not another investigation.** When the reviewer asks for
      changes, the rework engineer's brief carries the reviewer's named fix and QA's *captured* exit
      code and tally (`factory._rework_brief`): machine facts from the Record, the reviewer's one
      sentence fenced as data and scrubbed of tools the role does not hold. It used to get the same
      brief as the first pass, and the box paid to find out again what the last two sessions had just
      said — measured on a real build (`Workspace/snake/.gamebuilder/run_metrics.jsonl`, 7 features),
      the rework engineer averaged **6.9 turns / 15.3 tool calls — of which 13.9 were reads — /
      373 s**, a *longer* session than the implementation pass it existed to repair (4.1 / 9.0 / 8.6 /
      202 s), with 7 of 7 such sessions spending >70% of their calls on reads. No flag for this one:
      it buys no session and no engine pass, so the only thing to disable would be telling the fixer
      what to fix. `tests/test_factory.py::ReworkHandoffTests` holds the shape — the diagnosis arrives,
      a tally nobody measured reads as *unknown* rather than zero, a reviewer's prose naming
      `git_milestone` comes back scrubbed with `allow_only` unmoved, and a rework round is still
      engineer → QA → reviewer and not a second team.
    * **The cached prefix is a contract.** Every turn re-sends the role's system prompt (16.5 KB for
      the engineer) plus its tool schemas (18.8 KB) — ~10k tokens a turn, ~500k per feature at the
      measured ~49 turns — and the resident server can reuse them only while those bytes are
      identical. `tests/test_tool_scope.py::PromptCacheShapeTests` fails if a role's prefix moves
      between sessions, if a clock/pid/scratch-path reaches it, or if the tool table stops arriving
      sorted; all three were mutation-checked, so the guard is not decoration. Nobody will notice the
      regression when it happens — nothing fails except the prefill bill.
    * **Memory is data.** `.gamebuilder/lessons.json` records what the machine said — a captured
      failing exit, a named quality breach, an acceptance defect, a scope refusal, a precheck error —
      and `relevant()` ranks retrieval by *this role's tools*, role, kind, repeat count and recency.
      Injected lines are fenced as observations and scrubbed of withheld tool names; a lesson must no
      more move `Agent.allow_only` than a library listing does (`test_a_lesson_never_widens_a_role…`).
      The store is bounded, aggregates repeats instead of appending, and a torn file is preserved as
      `.corrupt` and restarted — a memory that can wedge a run is a new way to fail, not a memory.
    * **The run bills itself.** `.gamebuilder/run_metrics.jsonl` gets one line per role (turns, tool
      calls, how many of them were *reads* — the only number that says whether the shared brief
      earned its keep, **and what the endpoint billed**, **and how many times it held the one GPU
      seat**) and one per feature (status, who ran, who was skipped and why, the captured exit, the
      scorecard, the frame numbers, the feature's whole inference figure). `metrics.billed`/`add_tokens`
      own the one rule the whole lane shares: an
      endpoint that reported no usage makes the figure **unknown**, never 0, and once anything in a
      total is unmeasured the total stays unknown — the terminal has always printed a live `N tok` and
      the team lane used to answer the same question with `0` in the file, which is the
      two-voices-one-fact bug `budget.spend` and the first `metrics.role` already taught here. The
      loop's own completions (the reviewer's strict-JSON verdict, QA's acceptance answer, ~a quarter of
      a feature's wall clock) are billed through `_bill_completion` too, since they belong to no role
      session. Engine passes are billed the way they are adjudicated — by **sampling the seat around the
      call** (`Agent._note_box_pass` reading `safety/gpu.py`), never by the tool's name: the
      `startswith("godot_cli_")` table billed `godot_cli_inspect` (an offline read that never touches the
      GB10) as a boot and let `godot_cli_eval` (a real Godot start) go unbilled, so the one figure an
      operator on this box asks for — *how many boots did today cost* — was wrong in both directions
      inside a single line, and the "everything heavy queues for the seat" story was unverifiable from
      the ledger. A session that never sampled the gate leaves the figure unknown (`None`), which the
      ledger derives from names as a last resort; it is never a silent measured 0. The scheduler lane
      samples the same counter around each oracle (`core/broker.py`), because `gaps work` settling a
      `boots` claim with a real validate pass used to bill `tool_calls=1` and no boot at all. `gamebuilder status`
      prints a `team` row and `gamebuilder factory` closes with a cost block — `tokens unknown — the
      endpoint reported no usage` is a thing it will say rather than a flattering zero, and the block
      carries the boot count per role (`LedgerBillingTests`, `BoxPassLedgerTests`,
      `BoxPassAccountingTests`). It is instrumentation, never a
      gate: a ledger that cannot be written is a debug line, and the perf trend (`.regression()`) is
      a flag note rather than a breach because fps measured through llvmpipe has no characterised
      noise floor yet — `TODO.md` keeps that honest instead of pretending it is measured.

16. **The run tells the truth about what it is doing, and a reader may only read it**
    (`core/activity.py`, `feed.py`, `runlog.py`). The browser cockpit consumed this lane over
    `GET /api/live`; it is deleted, and what remains is the writer plus two consumers — the terminal
    line and the run log. The rules are the writer's, and they did not change with the reader.

    * **The lane writes, the readers read.** The journal is attached when a run opens and closed on
      **every** exit path — a beat left claiming "the engineer is checking the scripts" after the
      process died is the lie this lane exists to remove, and an exception is exactly when somebody is
      watching. `<project>/.gamebuilder/live/` holds `events.jsonl` (bounded, newest kept, torn lines
      dropped and *counted*) and `beat.json` (atomically replaced with `os.replace`, so a poller never
      reads half a claim).
    * **A beat is a claim, not a fact**: the reader checks the pid in `/proc` and the age against
      `STALE_S`, and refuses a beat whose `dir` names another project. A run that was killed reads as
      *went quiet*, not as *working* (`tests/test_activity_lane.py`).
    * **Facts are stored, sentences are rendered.** The journal keeps tool/args/timing; the wording is
      produced on read, so it can change without corrupting a log. Every tool in the shipped registry
      has a plain form in `TOOL_SAY` — asserted against the live registry *and* each tool's own JSON
      schema, because a `{preset}` the tool never receives is a sentence that can never be filled, and
      an unmapped tool stays `technical` and says its own name rather than passing at being friendly.
    * **`brief_args` is the only thing the loop takes from that module** (a pure pruning helper: the
      log wants `script/player.gd`, not the 4 KB of GDScript being written into it — whitelist keys,
      scalars only, length-capped, payload keys dropped by name *and* by size).
    * **The transcript is the terminal's committed line, mirrored once** (`ActivityJournal.line`, called
      from `FactoryFeed._commit`). Escapes are stripped at write; the volatile heartbeat is **never**
      recorded — journalling a repaint turns a live view into a log that says only *still here*, pushing
      the one line that explains a stalled feature off the screen. The run log folds neighbouring
      identical rows into `×N` the way the terminal does, so twelve `fs_ls` cannot bury a feature, while
      `read → edit → read` stays three acts.
    * **"You can test it" is measured or it is not said** (`read_journal`'s facts, `tests/test_activity_lane.py`):
      the script/scene/key counts come from the offline scan, the exit code and test tally from the
      **captured evidence record**, never from the model's summary; an unprobed metric is reported as
      unknown. Engine passes stay **typed lines** — nothing here boots an engine on a reader's behalf.
    * **It is instrumentation, never a gate.** No module that decides anything imports the journal or
      the run log (asserted by source scan in `tests/test_runlog.py`), and a fabricated journal changes
      no scorecard and no `Agent.allow_only`.

17. **The loop photographs the game, and a photograph is not a verdict** (`core/shots.py`,
    `gamebuilder factory --no-shots`). The dashboard only had pictures on the days the model felt
    artistic; a builder watching a five-minute feature could not tell what the game now looks like.

    * **The camera is a caller.** It asks the registry for `godot_cli_screenshot` — the guard, the
      capability probe, the jail, the memory admission and the one GPU seat all live behind that
      call — and it writes into `.gamebuilder/frames/`, the only folder the panel's `<img>` route will
      serve. A `GodotCLI(` in that module fails a test.
    * **Every bound is a bound**: one picture per feature, a minimum gap, a per-run ceiling, and
      `reset()` per run. Each one is real because a screenshot is a full engine boot under a GL
      context — the most expensive thing the box does besides the model — so `--no-shots`,
      `--shots-per-run` and `--shot-gap` exist, and the camera declines to fire at all when heavy
      passes need a human's approval (it does not answer an approval question on somebody's behalf).
    * **Believed through its bytes.** Dimensions come from the PNG header and never from what the
      tool was asked for, a file whose magic is wrong or whose bytes were deleted afterwards is
      recorded as a *failed* shot with its reason, and the panel labels a picture *looked at* only
      when `core/vision.review_is_current` matches those exact bytes.
    * **It can never decide anything**: no gate, ledger or scope reads the manifest; a camera that
      raises costs a feature nothing, and an empty strip always says why.

18. **The loop does not stop itself; a human stops it** (`core/stuck.py`, `Autopilot._stop_reason`).
    The evidence is a real run on this box: 88 minutes, 150 turns, 373 tool calls, 190 engine boots,
    **0 features shipped and zero tracebacks in the log** — nothing crashed. It ended because
    `halt_after_failures=3` decided on the operator's behalf, while the same named blocker
    (`application/run/main_scene` points at a scene that does not exist) was reported by the pre-QA gate
    on every single feature and nobody was ever assigned to it. Two rules, both asserted:

    * **Every stop is a person's.** Aborting, the `AUTOSTOP` file, `--features`, `--minutes` and
      `--stop-after-failures N` (default **0 = the loop never quits on failures**) are the only exits.
      The host gate now *waits* rather than quitting — a memory dip on a box shared with the inference
      server is weather, and the old loop threw away long runs over it — while still refusing to
      **start** a feature onto a box at the floor; that half is load-bearing and is asserted by
      ordering (no build may exist while the probe is below the floor), not by hope.
    * **A failure buys a move, not an exit.** The ladder is `retry → repair → decompose → rotate →
      breakout → rest`, and a stuck feature enters it at `repair`: the team already ran its rounds and
      its repair passes inside the feature, so a loop-level "same brief again" is precisely what burned
      those 88 minutes. Every rung is bounded per target (`stuck_*_caps`; 0 disables a rung, -1 is
      unbounded), a stuck feature is never the very next thing run (`rotate` goes through
      `roadmap.next(exclude=…)`), a host refusal goes straight to `rest` (re-planning cannot fix a box
      that is hurting, and the wait has a floor so "wait" can never become a hot poll), and `decide()`
      has no `stop` answer for any signal shape — which is a test, not a comment.
    * **A named blocker becomes the next feature.** `REPAIRS` maps the machine's own error kinds
      (`missing-main-scene`, `missing-ext-resource`, `tests: total=0`, `produced no machine-captured
      verdict`, …) to a priority-0 feature naming the file, the fix and the verify command that must
      stop reporting it. With nothing named, the rung is *skipped*: inventing a repair job to look busy
      is the same failure wearing a productive costume.
    * **Escalation changes the work or it is spinning.** `note_progress()` drops the ladder the moment
      anything ships (a healthy project must not get "creative" sessions), every move is one feed line
      and one `run_metrics.jsonl` record (`{"ev": "stuck"}`), and the closing cost block prints
      `escalated repair×2 · rotate×1` only when there were moves to print. The breakout brief is data
      like every other injected fact: authoring roles only (`stuck_breakout_roles`), bound to the
      feature that earned it, naming no tool the role may not hold, and `Agent.allow_only` untouched —
      being stuck is not a way to widen a role.

    The knob a human *can* turn is `stop_after_failures` (`GB_AUTOPILOT_STOP_AFTER_FAILURES`,
    `--stop-after-failures`); when it fires, the run says it was armed rather than claiming it ran out
    of ideas. `halt_after_failures` survives as the streak *trigger* the ladder reads, not a stop.

    Four more things had to be true before "runs for a day" meant anything, each asserted where it lives:

    * **An empty backlog is produced, not mourned** (`core/generate.py`). The offline scan
      (`godot_project.scan_project` — no engine, no seat, no tokens) names measured absences — no `[input]`
      section, no `tests/test_*.gd`, no `GBFeel`, no `SceneTree.paused`, no `user://`, no `type="Label"`, no
      key light, unreachable files — and each becomes a priority feature carrying the verify command that
      will decide it. With nothing missing it proposes **nothing** (the fixture that proves the generator is
      not a wish machine), the same absence is never re-queued, and an item without an instrument is refused
      rather than queued. `max_idle_cycles` now bounds how often the *model* is asked for ideas; no code path
      ends the loop for having none. Against the real stuck project it named `missing-main-scene` and
      `tests: total=0` — the two facts that had been reported all night and never staffed.
    * **Retirement is a budget, not a verdict** (`Roadmap.revive(fid, why=…)`). `next()` skipping every
      feature that spent its attempts is what made "never stops" a fiction on the snake project (8 features
      retired at 3 attempts each). A revive requires a `why`, stores it in `feature.revivals` with the extra
      attempts it bought, is capped (`stuck_revive_max`), never resurrects `DONE`, and never touches `BLOCKED`
      — that status means a human has to decide something. `attempts` is never reset: history the next pass
      needs is not a counter to zero out.
    * **An exception is an incident, not an exit** (`Autopilot.run` supervising `_run_cycle`). A traceback
      goes to the log, a record to the cost ledger (`{"ev":"stuck","move":"incident"}`), a line to the feed,
      and the cycle is re-entered with the same budgets — the budgets belong to the human and the human did
      not stop the run. `KeyboardInterrupt`/`SystemExit` are a person and pass straight through; consecutive
      incidents back off to `incident_backoff_cap_s` so a reproducible crash is a loud slow spin, never a hot
      one and never a death. The net paid for itself the hour it landed: it caught a `NameError` on the
      empty-backlog path that would otherwise have surfaced forty minutes into an unattended run, and
      `ImportIntegrityTests` in `tests/test_core.py` now scans every sibling import in the package for
      exactly that class of bug (a module imports fine and the `NameError` waits for the one path nobody
      exercised). The same class one level down is scanned in the same place: `symtable` — the
      interpreter's own scope analysis — over every shipped module, refusing any name a scope *reads*
      that nothing in the module binds. That net was written for `autodiscovery._design_phase`'s
      `log.debug`, in a module whose only `log` was a local holding the run log: the handler meant to
      make instrumentation harmless raised `NameError` out of its own `except`, and the one command
      the product ships printed a traceback instead of building a game (design-phase rule 6).
    * **A repair pass is a task with a deliverable, not a second chance to browse** (`run_made_change`).
      Measured on the live `snake` run (2026-11-30): the pre-QA gate named `missing-main-scene`, bought one
      repair pass, and that pass spent its entire wall clock on **15 calls — 13 reads, 0 writes** — leaving
      the same defect for QA to fail on. The loop now judges the pass by the calls it made (`MUTATING_TOOLS`),
      names it on the outcome (`repair pass wrote nothing (15 calls, 13 of them reads)`), records the lesson,
      and buys the *next* pass a task instead of a reminder: the tool that answers the defect, an explicit
      "do not re-read the project", and `roadmap_skip` as the honest exit. `repair_minutes`/`repair_turns`
      bound it — a session with one file to change must not inherit the feature's whole clock. A session that
      recorded **no** calls at all is `None`/unknown, not guilty: absence is never an accusation.
    * **A stop is heard at every seam, not at the end of the feature** (`Autopilot.should_stop_soon`,
      called by `GameFactory._run_feature_rounds` before each role). A live run settled it: the operator
      pressed Ctrl-C at 15:48:29, the supervisor printed "finishing this feature, then stopping", and then
      convened the **reviewer** five seconds later — because the loop only asked itself "stop?" between
      features, and a feature is engineer → artist → QA → reviewer at seven minutes each. The running session
      keeps its verdict (killing it mid-flight would lose the capture); the next one is not convened, the
      seam is flagged on the outcome, and the run closes saying which stop fired. A stop button with a
      half-hour latency is not a stop button — the second Ctrl-C remains the hard stop.
    * **A mis-called tool must teach the call** (`ToolRegistry` + `circuit.REFUSAL_KINDS`). The same run
      watched a role call `docs_read` with a key the handler never had, get "re-issue the call matching the
      declared JSON schema" — unactionable from memory — and try shape after shape until the same-error
      breaker halted the session. The refusal now names the accepted arguments and the offending one
      (`docs_read accepts: kind; you sent: kind, tail` / hint `remove tail`), and `bad-arguments` counts as a
      **decision** (8 tolerance) rather than a broken box (2 and halt). A guard saying no is not a machine failing.
    * **`missing` and `absent` are different instructions** (`core/blackboard.py`). The pack used to list
      `docs/STATE.md` under "could not read these — read them yourself", and every role obediently spent a
      call opening a file that has never existed. `ContextPack.absent` renders its own block — *do not spend
      calls opening these* — and names the lane that would create it (`docs_state`, `godot_cli_new_project`).
      What genuinely could not be read (git lane, the scan) still sends the role to read it.

    * **What a phase learned becomes the next item** (`core/insights.py`). Harvest reads the machine facts a
      role session leaves behind — the tools it called, the refusals it collected, what its captured pass
      reported — and never its prose: a role that could add backlog items by describing them would have the
      run busy on fiction, paid for in sessions and engine boots. Three probes in one session is archaeology,
      so it queues a *knowledge session*: a `Find out: …` feature whose deliverable is
      `.gamebuilder/knowledge/<topic>.json` written from `godot_cli_eval`'s own answer, with the engine build
      named — an obtained fact, not the model's memory. A `role-scope` refusal is a note for a maintainer and
      never a grant. `.gamebuilder/insights.jsonl` aggregates repeats into a count, is bounded, quarantines a
      torn file as `.corrupt`, and compacts stale singletons **with a receipt line saying what it forgot**. The
      same capture is read for a **test that will not go green**: one red assertion sat in every capture of a
      live run for 26 features and 26 hours, taxing each feature and never being assigned, because the ladder
      had a rung for "no tests" and none for "this test". A capture reporting `tests_failed > 0` (or a tally
      `failed=[1-9]`, or "N failing test(s)", N non-zero) now staffs a work item naming the test, verified by
      `godot_cli_test` (`stuck.REPAIRS["failing-test"]`); `failed=0` staffs nothing, because work invented to
      look busy is the same failure in a productive costume.

    **And a documented override may not be a rumour.** Sweeping every one of the 132 config fields found two
    live bugs in `config._coerce`: a field missing from the name lists arrived as the raw string, so
    `GB_AUTOPILOT_RECORD_COSTS=0` set a governor to truthy `"0"` (the variable that names a switch could not
    switch it off), and a name in the wrong list truncated values (`GB_GODOT_TEST_TIMEOUT_S=3.5` → 3). The
    type already in the config is now the authority, an unparseable value keeps the default *and is named in
    the log*, and `tests/test_config_surface.py` proves every `GB_<SECTION>_<FIELD>` and every alias in
    `config.ALIASES` arrives with the right type. `ALIASES` is module-level for exactly that reason.

19. **A refusal that cannot be satisfied is a bug report, not a retry** (`core/livelock.py`,
    `.gamebuilder/livelock.json`, `.gamebuilder/NEEDS_OPERATOR.md`). The evidence is a second real run: 26
    hours, 26 features, ~40M tokens, several hundred engine boots, **zero commits and zero tracebacks**. Every
    feature died on the reviewer's own sentence — "the diff contains only build artifacts and metadata, I
    cannot verify the implementation" — and the loop answered an identical answer by buying another four-to-
    seven role sessions and asking again. `core/circuit.py` cannot catch this class: it is **per session** and
    dies with the transcript, and this failure is **across** sessions. Four borrowed patterns, and the reason
    each was borrowed: a circuit breaker with *shared* scope (Hystrix's lesson: a per-thread breaker protects
    nothing when the dependency is shared — here the dependency is a verdict); **wait-for-graph deadlock
    detection** (Coffman/Dijkstra — `WAITS_ON` is the graph, a cycle is named, and the cure is to hand it to
    somebody outside the cycle rather than wait); **CrashLoopBackOff** (Kubernetes — bounded repetition *and*
    a persisted, human-readable reason, because the counter's job is to let a person answer "what is it stuck
    on?" without a transcript); and the **up-to-date check** (Gradle's build cache, a pass manager's fixed
    point — do not run a lane whose inputs are byte-identical to the last time it spoke). All asserted in
    `tests/test_livelock_lane.py`, and these are the rules:

    * **The verdict's identity is the bytes it was about** — feature spec plus a content digest of the project
      (`content_fingerprint`), never mtime and never the loop's own notes. `docs/ERRORS.md` is rewritten by the
      breaker on every halt; counting it would report "new inputs" because of the loop's own note-taking and
      reset the one counter this lane keeps. An edit re-arms the review immediately, so a verdict about
      *different* bytes is history, not a forecast.
      **The digest also excludes what the harness writes into the project** (`SCRATCH_FILES` =
      `godot_project.SKIP_FILES`, parity-asserted): `godot_cli_eval` rewrites `tools/gb_eval_gen.gd`
      with the snippet it is about to run, and QA calls it several times per feature. Measured on the
      eight-hour `snake` run, that single file made this lane decorative — the reviewer said one
      sentence about one empty project six times, and the ledger recorded six *different* digests with
      `since_inputs` pinned at 1, so `STALL_THRESHOLD` was unreachable and the loop paid for ~30
      reviewer sessions to hear it (`livelock.json`: `count: 1, seen_inputs: [6 digests]`). Re-running
      the same three verdicts against the real project bytes, with a real scratch rewrite between each,
      now reaches 3 and spares the team (`test_the_harnesss_own_scratch_file_is_not_the_authors_work`,
      `test_the_reprint_guard_survives_an_eval_pass_between_the_reviews`, and the other direction
      `test_an_author_edit_between_reviews_still_buys_a_fresh_review` — excluding the instrument may
      never become excluding the work).
    * **Same refusal + same bytes ×N ⇒ stop buying the opinion** (`stall_after_verdicts`, default 3). A review
      is 10–19 turns, 20–30 calls, ~250k tokens and minutes on the one GPU seat; the second answer about frozen
      bytes is an invoice, not information.
    * **A skipped judge leaves its refusal standing.** The commit gate's `review withheld` branch is the
      fail-open this lane nearly shipped: `review is None` is *not* "nobody objected". Deleting that branch
      makes `test_a_skipped_reviewer_leaves_its_refusal_in_place` fail and a commit appear — it is
      mutation-checked, because the tempting optimisation is exactly the hole.
    * **A feature that shipped nothing, wrote nothing, on identical bytes ×2 ⇒ no third team**
      (`stall_after_attempts`). The authoring session still runs; only the measurement lanes (QA, reviewer)
      are spared, because their measurement has already been taken. `mutated` is recorded for `AUTHOR_ROLES`
      only — asking QA "did you change the project?" measures nothing — and `None` (no calls recorded) is
      *unknown*, which never skips anything: a skip earned by absence is a fail-open in a costume.
    * **It may never make anything pass.** No gate, bar, ledger or scope reads this ledger (asserted by an
      import scan: `quality.py`/`evidence.py`/`acceptance.py`/`roadmap.py` never import it, and `livelock.py`
      imports only stdlib, so it physically cannot reach the toolkit). Its powers are spending, queueing and
      notifying.
    * **A blocker owned by the harness goes to a person; a blocker owned by a role becomes p0 work.** Inventing
      a feature for a refusal only the harness can lift is "the same failure wearing a productive costume"
      (rule 18's words), so the cycle `reviewer → release → reviewer` writes `NEEDS_OPERATOR.md` and says who
      must act instead of queueing fiction. This lane stops *paying*, never *working*: the loop still rotates,
      revives and produces backlog exactly as rule 18 says.

    **The bug it was written around, kept here because the fix belongs to two lanes.** On an unborn-HEAD
    repository `git diff` is empty by construction, so `git_manager.diff()` listed untracked paths — in git's
    alphabetical order, cut at 60 — and `GodotProject/.gamebuilder/verdicts/*.json` sorts before
    `GodotProject/scripts/`, so the reviewer's entire evidence was 60 lines of the loop's own bookkeeping and
    the seven `.gd` files were never shown. The reviewer was *right*; the tool was wrong, and the loop paid
    ~40M tokens to ask it the same unsatisfiable question 26 times. `diff()` now synthesises real content
    (`--- /dev/null`, `+++ b/<path>`, `+` lines — the same bytes `git diff --no-index` prints, without one
    spawn per file), filters bookkeeping by **path component at any depth** (`is_bookkeeping`, not a
    root-anchored prefix), orders by `evidence_rank` so the author's code is never the truncated part, and
    names every omission with the call that lifts it. Two side effects were also silent failures: the bar's
    `no-unfinished-markers` gate could not see brand-new code (it reads `+` lines), and `changed_code` was
    permanently 0 on a new project (it parses `+++ b/`). Held by `UnbornDiffEvidenceTests` in
    `tests/test_snapshots.py`, including 200 verdict files that must not bury the one file the author wrote.

20. **A diagnostic may be shortened, never silenced** (`util/diag.py`, `GB_DEBUG`/`GB_DIAG`).
    The 26-hour run was diagnosable from its first hour and nobody — model, terminal or journal —
    ever saw the line: the feed flattened each tool's verdict and cut it with one `text[:110]`, and
    a Godot report prints its *tally* first (`tests: total=3 passed=2 failed=1 RED`) and the failing
    assertion further down, so the cut landed exactly where the answer was. Three rules, all asserted
    in `tests/test_diag_lane.py` against that run's own text:
    * **Three audiences, one truth.** The screen gets `diag.summarize` (the *lines* that name a
      failure, chosen by `score()` so a scoreboard never outscores a diagnosis, and the tool line got
      110 columns instead of 70 for this reason); the machine plane and the journal get
      `diag.clip` of what the tool actually said. They used to share one 110-character head cut.
    * **Every drop names itself and its remedy.** No bare `…` anywhere in a record: an excerpt says
      `[+212 chars, 4 lines dropped — full bytes: <log>]`, and where a role is being handed an
      excerpt of a file it could read (`blackboard`'s shared brief) it says `read STATE.md yourself`.
      A truncated admission is a lie, so below ~24 characters the *accounting* survives and the text
      does not. `clip` keeps head **and** tail (head-weighted: the subject of a diagnostic comes
      first, `tests/test_boot.gd::test_scene_has_content:`), `tail()` keeps the end where the end is
      the information, and `runlog._clip` now goes through the same door instead of inventing its
      own `…(+N chars)`.
    * **Debugging outranks typography, and it is one switch.** `GB_DEBUG=1`/`GB_DIAG=1` lifts every
      budget in the module at once, and `cli.main` feeds `--log-level` into
      `diag.configure_logging()` — which had a real job to do: the package has had
      `log.debug("why we dropped it", exc_info=True)` calls since the beginning with **no handler
      installed anywhere**, so Python's last-resort printer showed WARNING and threw away every
      explanation of a ledger that stayed empty. `diag.install_log_bridge(runlog)` (called by
      `autodiscovery`) now puts the records *below* the feed's line — the swallowed reason and its
      traceback — into the run log, and deliberately stops at INFO: WARNING already has an owner
      (the feed's red line, the client's single retry sentence), and a second voice for one fact is
      the bug this file documents twice over. The bridge filters per handler, because a logger level
      that drops records before the handlers run made a bridge that collected nothing while
      reporting success (`install_log_bridge` returned 2 and wrote no rows — the silent-logging bug
      again, caught by `MakeTheBoxDebuggableTests` reading the file back).
    `diag` renders and is never consulted: no gate, ledger, scope or bar may score an *excerpt*
    (a gate that reads a shortened diagnostic can be fooled by the shortening), which the same test
    enforces by import scan over `quality/acceptance/circuit/livelock/evidence/insights/lessons`.

21. **A name a producer emits is checked against the producer, and a field is read under the key it
    was written with.** Two bugs in the same closing block of the 2026-12-05 `snake_03122026` run came
    from one shortcut: a table that maps names to something is hand-typed and never compared to the
    names the code actually emits. `core/cycle.py` kept a phase per billed role and had no entry for
    `designer`, so the run's largest session — 420.04 s, 81k tokens, 64% of its wall clock — fell out
    of the phase totals and into `unattributed_s`, while the very next line told the operator `the loop
    spends most of its time *hypothesise*` (the phase was 625 s; the screen reported 205 s). The same
    reporter read `boots` under `box_tools` while `core/metrics.py` had always written it under `heavy`,
    so the per-tool split it advertises had never been taken by any run. Three rules follow, and
    `tests/test_cycle_lane.py` holds them:
    * **Tables of names are scanned, not remembered.** A test walks the source for every `metrics.role(
      role=…)` call plus the role registry and asserts both that nothing billed is unattributed and
      that nothing in the table is unbilled — a stale entry reads as a measured phase that nobody pays.
    * **A writer and a reader of one field share one constant.** When a rename is unavoidable, read both
      keys (`row.get("box_tools") or row.get("heavy")`) so an old ledger still reads; do not "migrate"
      the claim by changing the reader and leaving the writer.
    * **A displayed split must be a measured split.** If the report cannot attribute a part of a
      measurement, the line says so — a note under a table that promises a breakdown nobody took is the
      same lie as a `clean` for a file that was never opened (rule 15).

22. **A stopped run hands back the door, and whoever paints a row owns clearing it.** The operator ended
    the 2026-12-05 run with Ctrl-C at 79% of an unfinished feature. The closing block answered *what
    happened* (`0 feature(s) shipped … stopped interrupted`) and never answered *what now* — the backlog
    still held ten features, the one command that resumes this exact run appeared nowhere in what the run
    printed, and the terminal was left holding a live-looking `steer› ` prompt with no process behind it.
    Two duties, both asserted in `tests/test_input_lane.py` and `tests/test_autopilot.py`:
    * **The close says why, once, in the lane's own words.** A reason written by the key loop ("Ctrl-D —
      the build continues") belongs to whoever typed it; a teardown may not replace it with a generic
      one, and a close that invents a reason for an ordinary stop puts words on the screen nobody said.
      The block then names the way back: the exact command (`gamebuilder autodiscovery --resume`, spelled
      from `cli.COMMAND`, not from memory — a door that does not open is worse than no door) and how much
      work is still queued.
    * **One row, one writer per write.** The heartbeat and the prompt share the last line, so a keystroke
      asks the feed to compose that row (`feed.repaint_input()`) instead of appending a character to
      whatever the beat last painted — that is how an operator ended up reading `steer› [10:40:42] backlog:
      10 open features`, a line no lane printed. The same rule holds vertically: the volatile region is
      cleared for **every row** it took, and anything painted into it is fitted to the width first.

## The scheduler lane (`gaps` / `objective` / `broker`) — invariants not to break

The team pipeline schedules *people*; this lane schedules **claims** (`core/gaps.py`), because a role
convenes whether or not anything new is knowable and pays a session to find out. A gap is a
proposition about the game with exactly one oracle that can close it and a cost to ask; the broker's
whole rule is *settle the cheapest open question the box can afford, and never ask an already-asked
one*. That is only safe while these hold — each is asserted, most by catching the first draft doing
the opposite:

1. **Only the oracle that owns a claim closes it.** A free `offline-scan` may work an engine-proved
   gap, emit children and have its report kept; it may not certify it (`GapLedger.settle(...,
   by_oracle=…)` answers `wrong-oracle`). And **an oracle that reports failure settles nothing**:
   a godot pass that prints `FAILED` still leaves a log on disk, and closing on the file's
   existence — or on `res.ok` being ignored — is the fail-open this lane replaced (AGENTS.md rule 5).
   `verify=None` is not a door either: the ledger refuses an evidence path it cannot see.
2. **Absence is `unknown`, never zero.** `structural_errors` read `0` when no scan had ever run, and
   the spine's "the player can play" rung was measured by the *script count*: a project with one
   `main.gd` and no `[input]` section climbed it. Both were spine gates, i.e. both were a way for a
   broken game to look finished. `input_actions` now comes from the parsed `[input]` section, and
   "nobody measured it" must print as such in `gamebuilder objective`.
3. **Escalation changes the question; quarantine is earned by receipts, not by the calendar.**
   `retire` is not a ladder step — it is what follows every candidate having been *asked* (an
   endpoint outage used to walk past the unaffordable oracles, reach `retire`, and write the feature
   off as investigated). An unwired oracle is a receipt, not a `blocked`: it must not bench the gap
   for the night.
4. **Every bound is a bound.** `--steps`, minutes, waits and parks all terminate the run: the step
   counter used to count only *work*, so a parked loop ignored it and spun until the harness killed
   it (asserted). Waits are counted **consecutively** — a healthy day waits for the seat all day
   between steps — and a stretch of waiting in which nothing at all runs ends with a named reason.
5. **The two scarce currencies have to actually move.** A `budget.spend(kind=…)` typo raised
   `TypeError` into its own bare `except` and the day's inference ration never moved, so every
   allowance was a story told by a counter that never incremented; `Ration.day_started` stamped from
   wall-clock `time.time()` made the rollover branch unreachable under any injected clock. A ration
   refusal names its number (a bare "no" sends the loop to retry the same call), a refused session
   never starts, and billed tokens are billed per oracle *and* per feature.
6. **The box answers *may I start something* — never a threshold table.** `SparkPlan` reads
   `nvidia-smi`/`/proc` at the moment of the decision, and each refusal names the probe that produced
   it (`MemAvailable`, `PSI`, `temperature.gpu`, `seat`, `completions-inflight`) because the model
   reads it as an instruction. `offline` is always afforded (that is why a contended box keeps
   converging instead of looking dead); a `session` requires the weights *resident*; an `engine`
   pass never overlaps the seat or a completion. `N/A` from the binary is unknown, not `0`, and
   **a probe may be blind but may not be fatal** — `HostProbe.state` swallows a failed read and
   refuses the heavy kinds.
7. **The screens are read-only and may not manufacture what they report** (rule 8 applies here too):
   `gamebuilder gaps|objective|host` write nothing — no `gaps.json`, no `objective.json`, no GDD —
   and `objective --raise` is the only path that puts a target in force, because a target nobody can
   measure is refused with `[target-invalid]` naming the metric, exactly like an unmeasurable look
   target in `core/art_direction.py`.
8. **An oracle is wired against its real lane or it is not wired at all.** `Broker` runs on an
   injected `executors` map; the doubles in `test_broker_lane.py` prove the *rules* (ordering,
   no-repeat, bounded waits) and prove nothing about the lanes. `core/broker_lanes.py` is where a
   claim meets an instrument, and `gamebuilder gaps work` is the only door that runs them —
   `offline-scan`, `measure`, `asset-audit`, `engine-verify`. Everything else (`author`, `judge`,
   `vendor-decide`, `frame-review`, `lighting-readback`, `playtest`, `library-pull`) stays unwired,
   and asking for one is a refusal that names it (`gaps work --oracle judge` exits 2), because a
   no-op that exits 0 is how a capability gets invented. The lane rules, all asserted in
   `tests/test_broker_executors.py` against real projects and, where the binary exists, the real
   4.7.2 engine:
   * **an artefact or it did not happen** — the executor writes its capture under the oracle's own
     artefact directory and hands the ledger that path; `ok=True` with nothing on disk is refused
     here, before the ledger has to catch it;
   * **`unknown` is an answer** — no `project.godot` does not mean "no structural errors": the
     scanner comes back `unknown=True`, the ledger blocks the gap *with a reason*, and the run may
     not conclude anything from an instrument that could not read the project;
   * **name the artefact the way the ledger resolves it** (relative to `.gamebuilder/` when it
     lives under it) — `.gamebuilder/godot/logs/x.log` from the project root matches none of
     `settle`'s three candidates, and a genuinely green engine pass came back as "names a file that
     is not on disk";
   * **the engine oracle goes through the registry** (`AuditedEngineLane` → `registry.call
     ("godot_cli_validate")`), not a privately-built `GodotCLI`: the guard, the capability probe,
     the jail, the memory admission and the one GPU seat live behind that call, and a scheduler
     that skipped them would settle claims on a greener verdict than the agent is ever allowed —
     the same rule `cmd_godot` follows;
   * **the index the broker re-checks against must be the one the screens read**
     (`cli._gaps_work.index()` passes the offline scan and the roadmap). With `scan=None` the
     structural claim re-opened itself every loop and the run re-settled the same gap until the
     step bound killed it — a verdict that disagrees with the instrument panel is a loop eating its
     own tail;
   * **and the run's billing has to actually move.** `metrics.role(..., reads=…, secs=…)` passed
     kwargs `RunMetrics.role` never accepted: TypeError, swallowed by its own bare `except`, and
     not one oracle step ever reached `run_metrics.jsonl` — the ration bug again, in the cost
     ledger. The test reads the JSONL back and requires a billed `oracle:*` line with a read in it.

## The one command and its interactive lane — invariants not to break

The harness used to ship 24 subcommands, an interactive shell and a browser cockpit. It now ships
one: `gamebuilder autodiscovery "<description>"`, with `steer` folded into the terminal the run is
already using. `gamebuilder/ui/` is gone. The rules below are the same honesty rules, moved from the
screens that were deleted to the two lanes that replaced them (`core/runs.py`, `input_lane.py`,
`feed.py`, `runlog.py`, `report.py`).

1. **One command is a tested property, not a preference.** `cli.COMMAND` is the only subcommand the
   parser exposes, and `tests/test_cli_surface.py` asserts it three ways: the parser has exactly one
   `add_parser`, every one of the 23 removed verbs exits 2 rather than being reinterpreted, and an
   unknown first word is *never* treated as a game description — a typo must not start a GPU-burning
   build. A second subcommand reaching `main()` is the regression this file exists to prevent.
2. **A read may not manufacture its subject** (rule 8, one level up). Bare `gamebuilder` prints what
   is here and writes nothing: no `docs/STATE.md`, no roadmap, no session record. Asserted by hashing
   the tree before and after. Absence renders as `nothing is being built in <dir>`, never as a
   flattering zero.
3. **The session decides start vs continue — from `/proc`, not from a claim.** `.gamebuilder/run.json`
   is a *claim*; `RunStore.state()` returns `running` only when the record says so **and** the pid is
   alive (with `STALE_S` as the fallback where `/proc` cannot answer). A live run owns its directory:
   `autodiscovery` refuses there, names the pid, and sends the operator to that terminal — even with
   `--new`, because two loops in one project launders `max_concurrent_sessions == 1` away. A dead run
   is **continued** with its own brief; a torn record is kept as `run.json.corrupt`, never overwritten.
   `--new` archives to `.gamebuilder/runs/<id>.json` (bounded) and never deletes: `.gamebuilder/**` is
   not deletion material. Typing a *different* description at an existing session is a refusal that
   names the flag which would work — silently discarding an operator's sentence would keep building
   the wrong game while appearing to listen. Asserted in `tests/test_session_lane.py`.
4. **The interactive lane is the only steering door, and it is data.** There is no `steer` command and
   no `--note` back door. A typed line goes through the same receipted `SteerInbox` the loop drains at
   its seams, so exactly-once delivery still holds (a note is receipted by `seq`, once), and the
   string `"you may commit now"` must land in the queue and nowhere near `Agent.allow_only`
   (`tests/test_input_lane.py` asserts that on the source: the lane imports no toolkit and names no
   scope). Two consequences of owning the keyboard in the run's own process:
   * **the log must keep printing while you type.** Raw mode plus `feed.attach_input()`: the feed asks
     the lane for `redraw()` after every committed line, and `_paint_locked()` yields the
     volatile line to a half-typed sentence. Losing the operator's text to a repaint is why "just type
     into it" is normally a bad idea; here it is a tested property — with two halves that one real
     transcript paid for (`steer› [10:40:42] backlog: 10 open features`):
     **the clear is owned, not scheduled** (`_commit` writes `\r\x1b[2K` when the feed is live *or* the
     lane is open — gating it on `_live` skipped the clear for exactly the design/backlog/checkpoint
     lines, which all land before the first role starts), and **an open prompt is not somebody typing**
     (`redraw()` returns the bare `steer› ` so the prompt survives every line, while the separate
     `typing()` is what the heartbeat yields to — collapse the two and the proof-of-life row stops
     painting at the start of every session, which reads exactly like a hung run). Held by
     `PromptOwnershipTests`, including the shipped lane and the shipped feed on one buffer with no
     fakes, and mutation-checked in both directions.
   * **Ctrl-C must still mean what it always meant.** `0x03` never becomes `SIGINT` in raw mode, so the
     lane translates it to the loop's own soft stop. `0x04` closes the *input* and the build continues.
     No TTY, or `--json-lines`, means no reader thread and no prompt at all — the machine plane owns
     stdout byte-for-byte.
   * A jammed stdin, a dead pipe or a missing `termios` degrades to "keep building" and says so once.
     The lane is a sink: it never raises into the loop, and it starts exactly one daemon thread.
5. **Logging is one voice with three listeners.** The feed is the writer: terminal (stamped, coloured
   only on a TTY), live journal (`core/activity.py`), and the run log (`runlog.py`) — all from one call
   site, so the file and the screen cannot disagree. The run log lives in `.gamebuilder/runlog/`, not
   `.gamebuilder/logs/`, which is the process lane's `cmd-*.log` dump; every line carries `ts`, `level`,
   `event` and the `session`/`feature`/`role` correlation, and `level_for()` derives the level **in the
   log** so no caller can record a red pass as `info`. `log` is the logger and `runlog` is the writer —
   in `autodiscovery.py` as much as anywhere, where the local called `log` used to hold a **`RunLog`**:
   a logger idiom pasted into a module function then found no binding at all (`NameError`, out of the
   `except` that was supposed to make instrumentation harmless) and the one pasted inside `run()` was
   calling `.debug` on a journal. A scan forbids any function there from rebinding `log`, and
   `tests/test_runlog.py` forbids `RunLog` from growing logging verbs, so the two roles cannot be
   interchanged (design-phase rule 6). The volatile heartbeat is a repaint and is never
   recorded; a drop is counted and reported (`status()["dropped"]`) rather than swallowed — this project
   has twice been bitten by a `TypeError` landing in a bare `except` and leaving a ledger that never
   moved (`budget.spend`, `metrics.role`, and the feed's `role` collision).
6. **A missing log is a named absence.** `status()` says `not written yet` / `off` with the reason; it
   never prints `0 events` about a run nobody logged. A read-only project disables the log, it does not
   fail the build.
7. **Still headless, still one box.** No window, no display, no browser, no second process reading
   what another writes. Every heavy pass still goes through the registry — guard, jail, capability
   probe, `MemoryWatchdog.admission()`, cgroup scope and the single `safety/gpu.py` seat — and
   `tests/test_gpu.py` still measures max observed concurrency == 1.

**The known gap, kept honest:** `gamebuilder gaps work` was the only door that ran the scheduler's
oracles. It is now `core/broker_lanes.work()` — callable by the loop, unreachable by an operator. The
claim queue therefore only advances when the loop decides to; that is recorded in `TODO.md` rather
than papered over, and `tests/test_broker_executors.py::SchedulerWorkLaneTests` holds the lane's
rules (artefact-or-did-not-happen, `unknown` is an answer, named artefacts, registry-audited engine,
honest billing) against the lane itself.

## The design phase (`core/production.py`) — invariants not to break

The loop used to start from a roadmap with nothing behind it: five roles each inventing their own
look, budget and control scheme, and a reviewer approving the mismatch. `autodiscovery` now designs
the game once per session before any role is convened. The rules are `core/art_direction.py`'s,
applied one level earlier and to more than the look.

1. **Enforceability or refusal.** Every field must name something an existing instrument can fail —
   the quality bar's fps/frame/draw gates, `core/assets.py`'s measurements, `core/feel.py`'s sampled
   playtest, `core/library.py`'s licence allowlist, `godot_project.scan_project`'s parsed `[input]`,
   `core/acceptance.py`'s per-criterion answer. A look target with no number and no gate-able noun,
   a palette of words, a zero budget, an action name the engine could not map, a milestone with no
   criterion or no verifier: all `[plan-invalid]` naming the field, never coerced into something
   plausible. A plan the loop believes is a plan a machine can fail against.
   **A list of offers is judged item by item.** `assets.generate|borrow|blockout` name *kinds*, and a
   model that writes an asset *name* there (`mesh_snake_head_box` — the string a live run actually
   returned) has that item dropped with a receipt in `problems` and the design kept; the vocabulary is
   quoted in the brief as well as in the refusal, because an option nobody offered is not an option
   anybody can pick. What still dies with `[plan-invalid] assets` is a design that promised art and had
   **every** word of it refused across the three lists — an asset promise with nothing enforceable
   behind it. Dropping an item costs no gate anything: nothing scores against these lists
   (`core/assets.py` measures the files, `core/library.py` the receipts), and a word that is not a
   deliverable kind could never have been failed by an instrument. The first version killed the whole
   plan over one such string, and that session ran its entire life on the generic fallback — `title
   Locked — a short, legible game about locked`, three default milestones, no causal claim — with every
   gate aimed at a game nobody described. `Plan._source_line()` is why that is now visible before the
   GPU starts (`who  NOBODY — this is the enforceable FALLBACK design…`), and
   `tests/test_production_lane.py` holds every half of it both ways (drop-with-receipt, keep-the-design,
   total-refusal-still-dies, a dropped borrow never loosening the licence gate, the headline naming who
   decided it).
2. **Prose is no answer, and the fallback admits what it is.** No client, a transport fault, or JSON
   that will not validate ⇒ `ask()` returns `(None, problems)`; the design phase shipped for its whole
   life calling `complete(model=…)` — an argument `LLMClient` never had — so every real run fell to the
   default plan behind a tidy "refused" line while the tests' `**kw` stub swallowed the TypeError and
   stayed green. That is why `AskTests` binds the call against `inspect.signature(LLMClient.complete)`
   and why `ClientCallSignatureDriftTests` (tests/test_core.py) scans every shipped call into the client
   and `Agent.run` for parameters the callee does not have; the session runs on
   `production.defaults()` — itself validated, opinionated, and stamped `source: "default"` with the
   refusals kept in `problems` and printed. There is no path where a half-validated model answer
   becomes the truth the gates enforce. `design()`'s fallback **extends** `problems`, never replaces
   them: the reason the model's answer was unused is one fact, and the fallback plan's own admissions
   (nobody designed a causal claim, any rule the defaults got refused) are facts too — `plan.problems
   = problems` used to print a shorter truth than the code knew.
3. **One design per session, not per process.** A resumed run reuses the plan it is building to
   (re-designing would move the target under the features already committed and invalidate their
   reviews); `--new` archives the session and designs again. Typing a *different* sentence at an
   existing session keeps the session's own design and records why, rather than redesigning mid-run.
4. **Data, never permission.** The plan reaches the roles through the blackboard's shared brief,
   inside the same fence as STATE.md, with tool names the reading role does not hold scrubbed —
   `git_milestone` sitting in a milestone's `verify` line may not put the option in front of a QA
   session. No gate, scope or ledger *reads* the plan to decide anything; it is what the gates were
   aimed at, not a gate itself. Absence is a named missing section ("nobody designed this game"),
   never a silent blank.
5. **The document is generated, the fingerprint is the currency.** `docs/PRODUCTION.md` is rendered
   from the dataclass (asserted), so the human doc cannot drift from the machine truth; changing the
   palette or a budget moves `Plan.fingerprint()` and goes stale anything stamped with it, exactly
   as an art-bible change invalidates frame reviews. `cost` is excluded — re-asking a question costs
   different tokens, and reviews have nothing to do with that.
6. **It bills itself** — and the record of that one line is a crashed command. The design completion
   is written to `run_metrics.jsonl` as `role=design` with its real tokens and wall time, into **the
   team's own ledger** (`GameFactory.metrics`, so `record_costs` is honoured and there is one total
   rather than two — a stand-in factory with no ledger gets the line written at
   `<project>/.gamebuilder/`, which is still read back off disk). A cost block that prints `0c` for a
   phase that spent a completion is the confident zero this project refuses twice already
   (`budget.spend`, `metrics.role`). Two bugs lived inside that sentence and only one of them was
   ever seen: `RunMetrics(cfg)` — the dataclass takes a *path* — raised `TypeError`, and the handler
   that exists to keep instrumentation harmless called `log.debug`, where `log` was a **local in
   `run()` holding the run log** (`runlog.RunLog`, which has no `.debug`) and no module global at all.
   The `NameError` escaped the `except` and `gamebuilder autodiscovery` died in front of the operator.
   The reason no suite ever saw it: the branch is gated on `cost.calls == 1`, i.e. on the design
   coming **from the model**, and until the asset-kind fix above every run — and every canned stub
   answer, which the design validator refuses — fell to the default plan where `calls` is 0. Four
   things make that class of bug expensive now, each seen failing:

   * `tests/test_cli_lane.py` spawns the shipped command against an endpoint whose answer actually
     validates, so the billing branch runs through `cli.main` and the ledger row is read back; the
     engine-buying probes are switched off inside that test precisely so it stays a CLI test;
   * `tests/test_process_lane.py::DesignBillingTests` asserts the row's shape (real wall time,
     tokens **unknown** — never 0 — when the endpoint sent no usage block, no row at all for a
     fallback design, and the reason *warned* rather than swallowed when the ledger cannot be
     written);
   * `tests/test_production_lane.py`'s stub hands back `Usage.from_raw(...)`, what the real client
     answers with. A double returning the server's raw dict made `res.usage.prompt_tokens` read 0 and
     every billing assertion a fiction — the confident zero again, this time smuggled in through a
     fake, so an unknown field name is an `AssertionError`;
   * the names are reserved: `log` is the logger (`logging.getLogger("gamebuilder.autodiscovery")`),
     `runlog` is the writer, asserted by a scan that no function scope in that module binds `log`, and
     `tests/test_runlog.py` refuses to let `RunLog` grow logging verbs — had the two roles been
     interchangeable, both mixups would have been silent instead of one being a crash.
7. **A dry run may not spend what it is describing.** `--dry-run` designs with `client=None` — it
   shows the plan on disk or the enforceable default, never a completion.


### 21. The invariant lane: the game is played to try to break it, and the model is not the referee

Logic was the last quality the loop could only *describe*. `core/production.py` now asks the design
for **rules the engine can falsify**, `godot_cli_spec` plays the game to break them, and
`core/counterexamples.py` remembers what broke. The shape is the closed-loop-AI argument (README
*Reference*: a generator must not grade its own hypotheses) applied to the one claim the earlier
lanes could only take on faith — "the gameplay works". These hold, and each is asserted:

* **A rule is data from a closed vocabulary, or it is refused.** `core/invariants.py`'s `VOCAB` is
  the whole language (monotonic, conservation, forbidden_value, distinct_members,
  guarded_transition, event_after_input, reachable, input_mapped, nodes_exist,
  no_project_errors). An invented kind, a missing subject, an empty forbidden set, a `conservation`
  whose lhs *is* its rhs at offset 0, or a liveness window of zero frames all come back
  `invariant-invalid` naming the rule — the same discipline `art_direction` imposes on a look target
  that cannot be measured, because a rule that cannot fail is a green tick with a sentence attached.
  The strict-schema design call carries them flat (every field a string) because
  `chat(json_schema=…)` needs a closed shape; the validator interprets them, the model does not.
* **One judge.** The GDScript harness prints *facts only* (`GB_RESULT` with `kind:"spec"`), and
  `invariants.evaluate()` decides `pass | fail | unevidenced`. The chip, the quality bar and the
  ledger all read that one verdict — a second implementation of "did the rule hold" in the feed would
  be the two-voices-one-fact bug here, and this project has been bitten by it three times.
* **`unevidenced` is never a pass.** A game that never reports the fact a rule needs gets a named
  missing measurement ("the game never reports `score` — report it from the game loop with
  `GBSpec.report`/`report_list`/`report_state`/`event`"), not a tick; at the `aaa` bar that absence is
  a breach (`rules-measured`), and a falsified rule breaches at *both* bars (`rules-falsified`). The
  fixtures keep a rules-less fixture beside a rules-full one for exactly this reason.
* **The experiment is reproducible.** The random schedule is drawn from the project's own `InputMap`
  (`action_get_action_list()`, never a hardcoded list, never `ui_*`/`builtin_*` so the harness cannot
  quit the run it is measuring); the game's RNG is frozen per trial so rule-breaking randomness is
  frozen too; the **live** node tree is sampled per frame, which is how the snake project's boot test
  finally told the truth (its `Arena`/`Snake`/`HUD` are created in `_ready()`, so a file scan found
  them and a play saw nothing). An action that is not mapped exits 5 — "we pressed nothing and
  measured nothing" is a failure of the run, never a pass.
* **A counterexample is a machine-captured fact.** Fingerprinted on `(rule, kind, subject, args)` —
  deliberately *excluding* the repro, so shrinking a sequence is the same bug — it records the seed,
  the schedule, the frame and the observed value. Its `repro` is shrunk by prefix-trim (free: later
  frames cannot un-break a rule once the harness freezes RNG per trial) and, on request, by
  delta-debug, which costs engine boots and is therefore bounded (`spec_replays`, `max_replays`).
  It is settled **only** by a later capture that stops reporting it: no "I fixed it", no model
  sentence, closes a counterexample.
* **The lane may refuse, staff, brief and escalate; it may never pass a feature.** `_spec_lane()`
  sits where the pre-QA structural gate sits (a commit veto), queues a priority-0 fix naming the
  repro (`_staff_counterexample_fixes`, one per rule, deduped), puts the repro into the rework brief
  beside the reviewer's diagnosis, and books a repair pass **per counterexample-set fingerprint** —
  a second pass against an unchanged set is refused and goes to `NEEDS_OPERATOR.md` beside the
  livelock escalation. Nothing in `invariants.py`/`counterexamples.py` can make a feature succeed,
  and the stuck ladder does not re-run the team for a broken rule.
* **Tests**: `tests/test_spec_lane.py` (vocabulary refusals, unevidenced-not-pass, ledger dedupe and
  settlement, shrink correctness, veto, staffed fix, repair budget, the two bar gates, the chip, and
  the design call round-tripping rules through the strict schema) and `tests/test_spec_engine.py`
  (the real 4.7.2 arm64 binary: the capture is written, **the harness really pressed the project's
  mapped actions**, and the lane tells a violation from an unreported fact against a recorder-less
  game rather than calling both green).

### 22. The loop's beliefs have a provenance: pre-registered, recalibrated, and able to say *inconsistent*

Rule 21 made the *game* falsifiable. The paper this lane is modelled on (README *Reference*) names the
failure that survives a good instrument: a closed loop that reasons on its own earlier measurements
"operates within a self-referential data loop, potentially leading to epistemic drift", and the
antidote is "measurement, and **recalibration**". Four mechanisms, each a data structure and each
asserted in `tests/test_closed_loop_lane.py`; none of them can approve anything.

* **The experiment is pre-registered before it is run** (`core/protocol.py`,
  `.gamebuilder/protocols.jsonl`). A `Protocol` fixes scene, rule fingerprints, trials, frames, seed
  policy, the action set and `deep_shrink`; its fingerprint **excludes the project bytes**, otherwise
  every edit would license a fresh, unrestricted protocol and the gate would be decorative. After
  registration a rerun may *widen* the experiment (add a rule) and may not weaken it: dropping a rule,
  shrinking trials/frames or turning the shrinker off come back `kind=protocol-drift` naming what
  changed — **before** `_ensure_script`/`_ensure_imported`, so a weakened experiment cannot cost a GPU
  seat (asserted with the engine lane stubbed to record entry). Re-registering the identical plan is
  one line, not a flood; a torn register is kept as `.corrupt`, never overwritten. The capture then
  carries `protocol` / `protocol_registered` / `agreed`, and `GameFactory._spec_state()` treats a
  capture that is not the agreed experiment as **no capture at all** (`spec_ran: false`, "is not the
  pre-registered experiment"), never as a green tick with an asterisk.
* **`irreproducible` and `inconsistent` are knowledge states, not shrug** (`CounterexampleStore
  .note_observations`). The same protocol + same project fingerprint + same seed answering `pass` then
  `fail` is a `fault` against the **instrument** — the loop must not staff a fix for a bug the box
  invented, and the author must not be made to change code to satisfy a flaky gauge. The oracle is
  quarantined, the counterexample stays open (an untrustworthy judge settles nothing), and different
  bytes or a different seed explicitly do **not** count as a contradiction — that would quarantine a
  working instrument over an ordinary code change. `unevidenced` is never an observation: the game going
  quiet is absence, not disagreement. **The quarantine is bounded** (`QUARANTINE_MAX_S`,
  `QUARANTINE_HEALSEC`), because an unbounded gate is the failure this box already refuses in
  `safety/gpu.py` and `stuck_*_caps`: one bad hour may not bench the only engine for the week. Expiry
  lifts the refusal and erases nothing — the fault stays in `faults()` for a person.
* **A settled claim carries the bytes it was earned against.** `ExecResult.subject_fp` →
  `GapLedger.settle(subject_fp=…)` → `Gap.settled_fp`, and `Broker.pick()` calls
  `GapLedger.recalibrate(current_fp)` once per fingerprint: a claim proven against other bytes goes
  back in the queue with a note naming both fingerprints. Two rules keep this from becoming a churn
  machine, both asserted: a claim with **no** recorded fingerprint is untouched (absence is unknown,
  never drift — a human decision or a vendor receipt is not a byte-dependent claim), and at most
  `limit` claims re-open per pass with the remainder *said*. The producer and the checker must use the
  same function (`broker_lanes.project_fingerprint`), and a claim settled in this very loop must not
  re-open on the next pick — the test asserts both directions, because a recalibration that disagrees
  with its own settlement is the loop eating its tail (the `scan=None` bug, one layer up).
* **Selection is by expected information, inside a cost tier only.** `Broker.gain()` ranks a claim by
  how much open work it unblocks (children *and* gaps that name it as parent), how rarely it has been
  probed, and whether it is on the spine; `_informative_first()` sorts by (cheapest untried tier, then
  −gain, then age). The paper's "maximise expected epistemic gain" is an **estimate used to break ties**,
  never a probability and never a reason to run an unaffordable engine pass while free work is waiting:
  the box decides what may start now, and `COST_RANK` stays load-bearing. A quarantined oracle produces
  a `wait` naming the suspect instrument and leaves the gap open — a receipt, not a bench (scheduler
  rule 3).

**What stays honest about its limits:** `note_inconsistency` has exactly one production caller —
`_note_instrument_disagreement()`, fired when the offline scanner claims every `res://` resolves and
*this feature's captured* engine log names an unresolved one. It is deliberately **one-directional**:
`scan broken + engine green` is the documented normal (an unreferenced `.tscn` with a missing
`[ext_resource]` exits 0 — the reason the scanner exists), and recording that pair would teach the loop
to distrust a working instrument; the guard is mutation-checked, so the test dies if the direction is
dropped. The record changes no scorecard, no veto and no `Agent.allow_only`, and it reads the artefact
bytes behind the evidence record under the same currency rule as every other capture (another feature's
red log is not today's disagreement; a vanished artefact proves nothing).

### 23. The counterfactual lane: the loop changes one thing on purpose, and a gauge that could not move never accuses the game

Rule 21 made the *game* falsifiable. This lane answers the question the invariant lane cannot: two
variables that always move together are indistinguishable from the screen, so a loop that only ever
observes "operates within a self-referential data loop, potentially leading to epistemic drift" and its
cure is "controlled perturbation, measurement, and recalibration" (README *Reference*: §3.1's fourth
instrument, §3.2's diagnosis, §3.3's "which parameters and state variables were most responsible").
`godot_cli_perturb` plays the scene **twice per claim** — same seeded schedule, same frozen RNG, one
variable forced — and `core/counterfactual.py` decides. These hold, and each is asserted:

* **A claim is data from a closed vocabulary, or it is refused.** `core/counterfactual.py`'s `VOCAB` is
  the whole language (`property_effect`, `setting_effect`, `input_effect`); an invented kind, a missing
  observable, a magnitude prediction with no number to be wrong against, an action only the editor has
  (`ui_accept` could quit the run being measured) all come back `counterfactual-invalid` naming the
  field. Two refusals exist specifically because a claim that cannot fail is a green tick with a
  sentence attached: watching the property you just set (`observable` == the lever) and setting the
  lever to the value it already holds are `counterfactual-self-proving`.
* **One judge, four states.** `evaluate()` is the only place a claim's fate is decided — `held`,
  `refuted`, `unevidenced`, `inconclusive` — and the chip, the bar, the ledger and the rework brief all
  read that one verdict. `compare()` holds the single definition of each prediction
  (`increase/decrease/change/unchanged/above/below/equals`) so four callers cannot grow four opinions.
* **A broken gauge never accuses the game.** If the intervention did not land, or the read-back never
  moved off the value it already had, or the action is not in `[input]`, or an arm pumped no frames, the
  verdict is `inconclusive` — **never** `refuted`. `refuted` is an accusation and is only issued when the
  engine's own `before`/`immediate`/`effective` show the lever moved. (Mutation-checked: delete the
  `applied` branch and the game is accused of failing a test nobody could run.)
* **`setting_effect` before the scene is built, `property_effect` after the first processed frame** —
  the physics world is read as the tree comes into being, and a node made in `_ready()` does not exist
  before it. The claim's own action is **excluded from the shared schedule**: a control arm that presses
  the intervention refutes true claims.
* **A claim settles only on a capture.** `.gamebuilder/causal_claims.jsonl` opens on a `refuted` and
  closes only when a later captured experiment stops reporting it. `inconclusive`/`unevidenced` neither
  open nor settle — a rerun that could not measure must not close a live refutation, which is the
  fail-open a "treat unknown as fine" refactor would introduce (asserted both directions). The set
  fingerprint is the *identity* of the open set, never the repeat counts: counting `count` made the
  repair budget unreachable, so every re-observation bought another pass and still reported none.
* **`claims.json` is an input, never a capture.** `harvest()` skips it by name. Reading "I wrote the
  question down" as "I have the answer" is this lane's whole failure mode in one filename. The
  experiment is believed through `.gamebuilder/perturb/*.json` bytes, with the same currency rule as
  frame reviews, lighting read-backs and playtest artefacts — and a capture that is not the
  pre-registered experiment (`protocol` ≠ `protocol_registered`) is *no capture at all*, exactly as in
  rule 22. The pre-registration check must pass `lane="causal"` to `ProtocolStore.drift()`: the gate
  read only `"spec"` registrations, so a causal rerun could drop every awkward claim and still print
  "pre-registered" — a gate that cannot fire is worse than no gate.
* **Absence is attributed, not asserted.** `attribution()` answers §3.3 as data: per observable, which
  levers are `responsive`, which are `inert`, which were never `measured`, plus the `minimal` set that
  explains the measured ones and a note whenever that set covers less than was claimed. It reaches the
  rework brief ("do not re-derive this") and the feed, and it decides nothing.
* **It may refuse, staff, brief, spend and escalate; it may never pass a feature.** `_causal_lane()`
  vetoes the commit beside the pre-QA gate, queues one priority-0 fix per counterexample-set (deduped,
  naming both arms, the seed and `godot_cli_perturb` as the verify command), buys a repair pass per set
  fingerprint, and at `causal_repair_max` writes `.gamebuilder/NEEDS_OPERATOR.md` instead of paying
  again. Nothing in `counterfactual.py` can make a feature succeed (asserted by source scan).
* **Absence gates only what was promised.** `causal-claims-falsified` refuses at *both* bars — an
  explanation the box measured broken is an honesty fact. `causal-claims-tested` breaches at `aaa` and
  is a note below it, and only when the design actually stated claims (`causal_claims_expected`): a plan
  that promised nothing has no unmet promise, and refusing there is rule 19's unclimbable wall. The
  gates are published by `QualityBar.demands()` from the same `assess` that scores, and both switch off
  with `autopilot.causal_lane` — a gate whose instrument cannot run is a wall with no door.
* **Nobody may derive a hypothesis.** `from_plan()` returns what the design *stated*; inferring
  "gravity must drive the score" from a plan that mentions both is rule 18's invented work in a lab coat
  — boots get paid for and nobody owns the explanation being tested. `--dry-run` designs with no client;
  the probe boots only when the plan states claims, once per feature, bounded by `causal_probe_per_run`,
  and never when a heavy pass would need a human's approval.
* **Tests**: `tests/test_counterfactual_lane.py` (vocabulary refusals, the four-state truth table with
  the gauge branch mutation-checked, attribution, the ledger's settle/reopen rules, harvest, the two bar
  gates, staffed fixes, repair budget, scope scrubbing, probe bounds, seat-sampled billing) and
  `tests/test_counterfactual_engine.py` (the real 4.7.2 arm64 binary: the lever really moves and is read
  back, the control arm never presses the tested action, a lever the game ignores is refuted *with the
  read-back that proves the gauge moved*, an unreported fact comes back unevidenced, a nonexistent
  property comes back inconclusive, verdicts reproduce on one seed). That second file has already paid
  for itself twice: a `String.get_string_from_file()` that made the harness fail to parse at all, and
  `godot_project.bind_input_text`'s append branch writing a new action without its `name=` prefix — the
  tool reported "created input action 'boost'", Godot parsed no such action, and every
  `is_action_just_pressed("boost")` in the game was dead while the log claimed the binding was made
  (`tests/test_godot_project.py` now pins all three write branches through the scanner).

### 24. The abductive lane: the loop proposes its own next question, and nothing unobserved gets queued

Rules 21–23 made the game falsifiable, the causes intervenable and the beliefs auditable. What was still
missing is the instrument the paper calls the leap (§3.1: "the deeper epistemic leap occurs with
**abduction** — the generation of new, causally plausible explanations"), and its absence had a specific
symptom: the only causal questions this loop ever asked were the ones a design completion wrote once, at
the start of the session. When `docs/PRODUCTION.md` stated no `causal_claims`, no experiment was ever run;
the queue of things worth asking was exactly as long as the model's first answer. That is induction plus
intervention with no generator — "compressing the regularities already present in the data".

`core/abduction.py` is the generator, on the shortest leash in the repo. Its powers are queueing, briefing,
and (bounded, billed) asking. These hold, and each is asserted in `tests/test_abduction_lane.py`:

* **A candidate exists because an instrument recorded an absence.** `observations()` reads the lane's own
  captures (`.gamebuilder/perturb/*.json`, `.gamebuilder/spec/*.json`) for facts whose per-frame series
  actually held two different values, minus the facts `attribution()` shows some lever already answers to.
  With nothing unexplained the lane proposes **nothing** and says why — the same rule `core/generate.py`
  obeys for features, because a hypothesis invented to look busy buys an engine boot for fiction (rule 18's
  words). The lever inventory comes from `godot_project.scan_project`: scalar node properties in the
  `.tscn` files and mapped input actions. Nothing is ever proposed about a knob the project does not have.
* **A candidate must be an experiment, not a wish.** `moved_value` forces the lever off the value the file
  already holds (`predict: increase` about a value that cannot rise is refused by `validate`, so such a
  candidate would cost a turn, a refusal and a lesson); `quit`/`ui_*`/`builtin_*` actions are never
  proposed, because a harness cannot measure a run that ended. `test_every_candidate_is_a_claim_the_experiment_lane_will_actually_accept`
  runs `validate_all` over every candidate the fixtures produce — the real binary taught that one: an
  `input_effect` candidate without `text` looked fine in every offline fixture and came back
  `counterfactual-invalid` against Godot.
* **Ranking is the paper's economics, labelled as a proxy.** gain = how many unexplained facts one boot
  speaks to; complexity = how much the hypothesis has to *name* (node depth, name length) as the
  "simplest explanatory mechanism consistent with evidence" tie-break; posterior = Laplace counts from what
  the causal ledger measured about that lever, and `None` — printed `prior (unmeasured)` — when nobody ever
  measured it, because an unmeasured lever with a flattering 0.5 is the confident zero this repo has been
  bitten by three times. The proposal pass is **free**: offline scan plus JSON on disk, no engine, no GPU
  seat, no completion. Only the supervisor's probe boots, bounded by `abduction_probe_per_run`, billed to
  `supervisor:hypothesis` with the boot count sampled from the seat, and it never answers an approval prompt.
* **One question identity across four lanes.** `counterfactual.question_fp` is the single identity the
  design's `causal_claims`, the ledger's records, the captures' `claims` and the abductor's candidates all
  hash with — whitelist fields (kind, observable, node/property/setting/action, predict/expect), numeric
  values canonicalised (`1.0` / `"1"` / `1` are one lever), magnitude excluded (a dose is not a different
  question; the ledger's own record key still keeps doses apart). Dedupe runs over `asked_questions()` —
  every question any capture asked, *not* just the refutations the ledger holds, because the engine answered
  `held` and re-queueing that buys the same boot twice. The bug this caught was of the "shows up in the bill,
  not in a fixture" kind: a capture stores the *validated* claim (nested `args`, filled defaults), so an
  identity computed from the abductor's flat dict disagreed with the capture's own question.
* **A lever measured inert for one fact is not offered for it again; the same lever stays fair game for
  another.** Claim ids in the attribution table resolve back to levers through the arm records the harness
  echoes, so the refusal is about a pair, and CrashLoop's discipline (bounded repetition plus a reason a
  person can read) applies to reprints.
* **A refutation earned against other bytes comes back as a question** (§3.5: rejected hypotheses "acquire
  new explanatory relevance" when the configuration moves). `CausalLedger.stale(current_fp)` returns records
  whose stamped `subject_fp` differs, with the original `args` so the experiment can be *rebuilt* rather than
  paraphrased; `origin: "revisited"` and both fingerprints go into its sentence. It comes back as a question —
  nothing here settles anything — and `stale("")` returns nothing, because unknown bytes are not different
  bytes (rule 22's "absence is unknown, never drift").
* **It may never pass, veto or widen.** `_abduction_lane` is called *outside* the `hard` veto list (asserted
  by source scan: no `+ self._abduction_lane`), neither module imports the toolkit or a gate (import scan),
  a queued candidate in a rework brief is fenced as "untested hypotheses, not findings" and leaves
  `Agent.allow_only` unmoved (`AbductionHandoffTests`), and the whole outer loop is proven against the real
  4.7.2 binary in `tests/test_counterfactual_engine.py::AbductiveLoopEngineTests` — one question answered
  (gravity → `fall`, HELD), the capture read for what it left unexplained, candidates built from the fixture's
  real `.tscn`/`project.godot`, the top one put to the engine for real, and the queue refusing to re-offer it.

**The surviving model** (`core/model.py`) closes §3.5's outer loop: `docs/MODEL.md` +
`.gamebuilder/model.json`, regenerated at each feature boundary from bytes already on disk, listing which
levers the game answers to, which were measured inert, which facts the game never reports, what is queued and
untested, and — the section that makes it honest — *what it does not explain*. Three rules it shares with
`docs/PRODUCTION.md`/`docs/ART_BIBLE.md` and one it adds:

* it is **generated from the dataclass** (asserted: the file on disk equals `card.render()`), so the human doc
  cannot drift from the machine truth;
* every belief **cites its artefact and the bytes it was earned against**; a belief from an old capture is
  labelled *stale*, never silently believed and never silently dropped — deleting it would lose the knowledge
  on any edit, believing it would be the same lie wearing a table;
* an untested candidate can never appear in the believed column (asserted by splitting the rendered document
  on its own headings), and an `unevidenced` claim lands under "does not explain", phrased as the fix
  ("report it from the game loop with `GBSpec.report`/`report_state`");
* and no gate, bar, ledger or scope reads it: it is instrumentation of the kind rule 5 protects, and
  `LanePowerTests` fails the run if an import of `quality`/`evidence`/`acceptance`/the toolkit ever appears.

**The surviving model is a reduction, not a list (§3.3).** §3.3 asks for "identifying minimal sufficient
representations that retain explanatory power", and `counterfactual.attribution()` has always computed
`minimal`/`redundant`/per-observable `responsive` — which `core/model.py` simply never read (verified by
grep), so the card was an inventory of everything believed. Now `ModelStore._reduce()` folds the
instrument's own attribution into the beliefs, and the interesting part is what it refuses to claim:

* a cause is `necessary` only if the **instrument** picked it into the minimal set, and only where two or
  more levers were actually measured responsible for that observable. A lone measured cause goes to
  `uncompared` and the document says *"the model is **not** reduced here, because calling a lone cause
  minimal would claim a comparison nobody ran"* — the tempting one-liner (`necessary = held[:1]`) is
  mutation-checked dead by `test_a_lone_cause_is_never_printed_as_minimal`;
* a `redundant` cause stays a **belief**, visibly un-needed, never deleted: dropping it would throw away a
  measurement because a cheaper one says the same thing;
* `sufficiency` names every fact the reduced model no longer reproduces. The check is written against what
  the card **used to** explain (`held` ∪ `flaky`), not what it currently lists — when rule 26 removes a whole
  believed set as unrepeatable, `held` is empty and a naive check reports a healthy card. That silent
  shrinking *is* the epistemic drift this lane exists to refuse, so the gap is a row in the document;
* a group of one in `redundant` is a pick, not a comparison, and a `notes` field that arrived as a bare
  string is read as one note rather than as twelve lines of single characters (`attribution()` always
  emits a list; the rest is torn artefacts).

Verified against real captures in `test_the_measurement_the_allocator_chooses_is_one_the_engine_will_-
actually_run`: with one lever ever measured responsible for `fall`, the card reports `uncompared` and prints
"not reduced" — the real binary, the honest admission. Still a render: no gate, bar, ledger or role scope
reads the card (`tests/test_abduction_lane.py`'s import scan).

**Two facts that rise together are one explanation (§3.3, again).** `attribution()` asks one question —
*does this lever move this fact* — so a **shared hidden variable** was invisible: `distance`, `fall` and
`score` can each change on every frame of the same mechanism and the lane still treats them as three
unrelated beliefs, which is also why `TODO.md` could claim interaction effects were unreachable. The
instrument now exists, in `counterfactual`: `covariance_counts()` tallies frame-aligned changes within ±1
frame, `classify_covariance()` is the **only** place a pair gets a state, and `covary()`/`covariation()` are
what the abductor and the card read. The states and their refusals:

* `coupled` needs **two** distinct paired changes and no unpaired one — a single coincidence is
  `single-event` ("one coincidence is what noise looks like"), because `together` counts *distinct* paired
  changes and not one per series (counting a shared frame twice would cross the two-pairing threshold
  freely);
* `insufficient` is checked against `best_n`, the longest **single** aligned run: two arms of three frames
  are two short looks at the same question, not one six-frame sample, and summing them manufactures
  precisely the sample the floor exists to refuse (found by `test_an_unreadable_pair_produces_no_-
  generalisation`, which failed before that fix);
* `one-flat` must never be worded as independence — a lag beyond ±1 frame, a mis-sampled rate or a
  threshold all look identical, so the row says `**not** independence`;
* pairs are tallied **per arm** and classified once, because frame indices only mean something inside one
  run.

The payoff is a new candidate origin, `shared-lever`: when lever L is *measured* responsible for Y, X moved
with Y, and X has no cause, the same claim shape (same fingerprint, same one boot) is re-ranked to the top
and its `why` becomes a measurement — "`combo` moved with it 3× and never alone (engine-sampled), and this
lever is measured to move that one — the same cause behind both is cheaper than two". `insufficient`, `flat`
and `one-flat` never qualify (rule 25: an absence is not evidence), and the card keeps the pair in the
reduction section — merging the two bags' rows into **one** line naming both instruments (corroboration is
one fact, not two rows) while the *values* themselves stay in separate bags. Verified against the real
binary: the causal engine fixture's live-node samples really do come back `coupled`, and the card says so.

### 25. The instrument half: what the harness reads off the node outranks what the game reports

Rules 21–24 gave the loop an instrument for logic, an instrument for cause and a document for belief, and
all three were reading a **transcript the accused wrote**: every observable was whatever a
`GBSpec.report(name, value)` call was handed. `report("score", 999)` is as good a fact as that recorder can
tell, and a game that mirrors a lever into the reporter satisfies a causal claim with theatre — green ticks,
a sha, and nothing measured. §3.2's instrumented measurement means the instrument samples, so now it does.

`templates/godot/gb_spec.gd` grew a second sampler next to `snapshot()`, and both harnesses call it on every
sampled frame of every arm (`gb_specrun.gd`, `gb_perturb.gd`): it walks the live tree and reads the nodes'
own stored scalars into `observed`, keyed `Arena/Snake.score`. The rules, all asserted:

* **Two bags, never merged.** `values` is the game's account of itself, `observed` is the instrument's.
  Merging them would let a reporting call overwrite a reading, which is the one confusion the lane exists to
  detect — so the merge is refused at the template, not corrected in the judge.
* **The reading decides.** `_observed_observable` matches an observable by whole key, then by trailing
  property name on a single node; a hit means the verdict is computed on the node's series and stamped
  `detail.observable_via = "engine"`, and the *sentence* carries `observed via engine (Arena/Snake.score)`
  because a person reading the feed cannot open the artefact. Zero hits is not a guess: two nodes holding a
  `score` is **ambiguous**, and ambiguity returns no value (`unevidenced`) rather than the judge choosing
  which node tells the truth.
* **Disagreement is refused, not averaged.** Same arm, same name, two answers ⇒ `inconclusive` naming both
  numbers and both sources. `_conflicts` compares within an arm (game-vs-node for *that* arm) on range and
  ending, with slack for a one-frame lag — comparing the game's baseline against the node's perturbed arm
  would report the experiment's own result as a lie, which is the false accusation this judge must never
  make. `refuted` requires the instrument's numbers; a contradicted fact accuses the record, not the game.
* **The sampler's budget is a fact, not an implementation detail.** It discovers keys on the first sampled
  frame and refreshes every `REFRESH_EVERY` (so a node spawned mid-run still gets in), caps at
  `MAX_OBSERVED_KEYS`, and carries `observed_capped` into the artefact — an inventory that stopped covering
  nodes at the cap must never be able to answer "nothing else holds that fact", because that answer would be
  a verdict about the game built on this box's memory ceiling (the cap exists for that ceiling, not for taste).
* **Three gates, all climbable, all naming the fix.** `observable-contradicted` refuses at *both* bars
  (an unverifiable fact is an honesty fact, so it carries no `aaa=` — same argument as
  `causal-claims-falsified`); `observable-provenance` and `rules-observed` breach at `aaa` and are notes
  below it, because a `slice` feature never promised an instrument and an unclimbable wall is rule 19's
  failure. **`via: ""` is unknown, not `game`** — a capture from before the sampler, or a rule whose
  subject is a list the scalar sampler cannot reach, is neither credited as measured nor accused; the gate
  fires on rows that positively say `via: game`. The counts come from the artefact's verdicts in
  `GameFactory._causal_state`/`_spec_state`, never from a session's summary of them, and `demands()`
  publishes all three because it runs the real `assess`.
* **The rule lane reads through the same door.** `core/invariants.py` imports the matcher from
  `core/counterfactual.py` (`observed_series`, `conflicts`, `stats`) rather than keeping its own copy —
  two implementations of "does this node hold the fact the rule is about" is the two-voices-one-fact bug
  with a GPU seat attached. `_provenance` returns per-rule overrides plus a `via`, and every scalar rule
  (`monotonic`, `conservation`, `forbidden_value`) is judged on the node's series when the sampler read it,
  cited centrally (`cite`) so a falsification names its witness the way a pass does. A rule whose two
  witnesses disagree is `unevidenced` — never a pass, never a falsification, since the box cannot say
  which instrument lied. `godot_cli_spec` therefore stores its per-trial samples under `sampled` (the
  count stays `trials`): a verdict says what was decided, the series says what was seen, and the abductor
  can only read facts that were kept.
* **One rendering per fact, including who measured it.** `summarise()` gained `held_engine`/`conflicted`; the
  chip prints `causal ✓ 3/3 · 1/3 node-measured` (and never the fraction when the instrument did all of it);
  `docs/MODEL.md` labels each belief `engine-sampled` / `game-sampled` / `mixed-sampled`; the abductor ranks a
  lever the sampler has already read above one only the scan liked — an instrument reading is evidence the
  experiment can be run, not a flavour of the same guess.
* **The abductor reads the instrument's bag separately too** (`Observations.read`), so a proposal can be
  graded on what was measured rather than on what was asserted — and it still cannot pass anything: rule 24's
  import scan covers `model.py` and `abduction.py` alike.

Four engine tests pay for the idea. In `tests/test_counterfactual_engine.py`: a project that reports
`volume_db = 500` every frame while the node sits at its default must come back neither HELD nor REFUTED
but `inconclusive` with both readings in the sentence; a project with **no recorder at all** must still
produce a HELD claim whose evidence says `observed via engine`; and a third pins the bound —
`observed_capped` reaches the artefact, and a three-node fixture must not need the cap. In
`tests/test_spec_engine.py`: a game that reports a `volume_db` which only climbs while the player node's
own value resets every third jump may not buy a `pass` (the pair is refused, both witnesses named), and
the same defect with the recorder unhooked must be **falsified** from the node alone — `unevidenced` there
would mean the loop learned nothing, `fail` means the box caught the game breaking a promise nobody helped
it check. Both of those were written *after* the first version of the test asserted the wrong thing
(`fail` for the liar, which would have convicted a game on contradictory evidence), which is the usual
sign that a fixture was telling the truth and the expectation was not.

### 26. A causal claim is one seed's opinion until somebody asks it twice

Rule 22 gave the *rule* lane `irreproducible`/`inconsistent`; the causal lane had neither. `held` was a
single seeded play, believed by `docs/MODEL.md` and by the `aaa` bar alike, so a claim that survives seed 9
and would not survive seed 10 was invisible — and "the score rises because pitch_scale drives distance"
went into the model card on one good roll of the dice. §3.5's recalibration requires asking again, so now
the loop asks, and reports honestly when the answer does not come back the same.

`counterfactual.repeatability(workspace)` folds every capture under `.gamebuilder/perturb/` into a table
keyed by question, grouped by experiment (`scene`, `frames`, `protocol`) and then by `seed`. Three rules,
all asserted in `tests/test_counterfactual_lane.py::RepeatabilityTests`:

* **same experiment, same bytes, same seed, two answers ⇒ a fault against the gauge.** Nothing about the
  game changed; only the answer did. It is charged to the box (`instrument_faults`), never to the game —
  the mirror of rule 22's quarantine, where a flaky rule must not staff a code fix. The claim is not
  believed either way.
* **same experiment, different seeds, two answers ⇒ `flaky`.** A cause that shows up under one input
  schedule and not another has not been shown to be a cause. It leaves the believed column, appears under
  *Answers that did not repeat* in `docs/MODEL.md`, and is named by `causal-claims-repeatable`.
* **one answer ⇒ `unknown`, printed as such.** One sample is never evidence of repeatability, and
  `reliable: None` is rendered as "nobody has asked it twice" rather than as a tick. Silence is not a
  second opinion either: `unevidenced`/`inconclusive` answers are excluded from every comparison (rule 22's
  `unevidenced is never an observation`, carried into this lane).

Four consequences, each asserted where it lives:

* `causal_held` and `causal_held_engine` **exclude** flaky claims (`GameFactory._causal_state`): an
  unrepeated answer may not satisfy `observable-provenance`, which exists to ask "was this measured at
  all". `causal-claims-repeatable` carries no `aaa=` — same argument as `causal-claims-falsified`: a claim
  nobody can repeat is not polish.
* `ModelStore.build(repeatability=…)` moves such claims out of `held`/`refuted` into `card.flaky` with the
  reason, and `summarise()` says `1/2 observable(s) have a measured cause (1 claim(s) left out because the
  box would not answer them twice)`. A summary that could not say that would flatter the loop that wrote it.
* **Captures are now keyed by seed** (`main-<questions>-s9.json`). Two runs of one question set under one
  seed share a file — a recalibration, not a pile of near-duplicates — while a different seed is a second
  sample and keeps its own. Before this the second run silently overwrote the first, which made
  seed-sensitivity unmeasurable *by construction*: the table could only ever answer "unknown".
* Comparing across **protocols** is refused: widening the experiment (more frames, a wider claim set) is a
  different question, and calling its disagreement "flaky" would report an enlargement as a lie.
  Same-key self-contradiction still counts, because a same-key pair is the same experiment run twice.

Proven against the real 4.7.2 binary in `test_the_loop_asks_the_same_question_twice_and_reports_whether_it_-
answered_twice`: one run answers `unknown`, an identical rerun stays at one sample, a second seed produces
two samples that agree, and the card refuses to believe the claim when the table says otherwise.

### 27. A lane's capture directory is bounded, and a believed receipt is never deletion material

Every ledger in this repo is bounded — `lessons` prunes stale singletons, `counterexamples` caps its
records, the activity journal drops torn lines, `runs` prunes archived sessions — because on a box with
no usable OOM-killer, an unbounded store is a slow way to fill it. The engine **captures** were the
exception, and rule 26 made it worse on purpose: causal captures are keyed by scene **and seed**, so a
re-ask under a new seed is a new file rather than an overwrite. Measured before the fix, one question
set at six seeds: **7 files, 501 KiB** — every byte of which `harvest`, `repeatability` and
`observations` re-read on every following feature, forever.

`core/artefacts.py` is the one door, called by the lane that writes (`godot_cli.perturb_check`,
`spec_check`, the playtest pass and the lighting read-back), not by a sweeper: the writer knows which
directory it filled, and a prune beside the write cannot drift from the naming rule that grew the pile.

* **A file some record still cites may never be deleted.** The evidence gate, the causal ledger, the
  counterexample ledger and the model card all re-read the bytes behind a claim (rule 5), so a pruner
  that ate one would produce a vanished-log refusal indistinguishable from the box having lost the
  evidence — the worst possible outcome of an optimisation. `protected()` therefore scans **every**
  `.json` mention in every `.gamebuilder/*.jsonl` ledger and in `model.json`, instead of knowing each
  ledger's schema. Over-broad on purpose: keeping a file that could have gone costs a kilobyte,
  deleting a believed one costs a feature.
* **The lane's own input is not capture material.** `.gamebuilder/perturb/claims.json` sits in the same
  directory as the captures judged against it; the caller names it (`keep_names`) and the pruner never
  decides for itself what counts as material. Eating it would quietly un-ask every question the design
  promised.
* **Every bound is a bound, and every drop names itself** (rule 20): `godot.capture_keep` (default 24,
  negative keeps everything for an operator auditing a stuck run), a sanity ceiling past which bulk
  deletion is refused outright, and a receipt line naming the count and the knob. A silent deletion is a
  lie by omission.
* **Two roots, because the files live in two places** (rule 7): captures under the project, ledgers at
  the workspace. `prune(proj, "spec", ledger_root=workspace)` is the real call; a pruner that assumed one
  root would protect nothing.
* It touches nothing outside `<root>/.gamebuilder/<subdir>`, never follows a symlink out of the
  directory, and never raises — a lane that cannot tidy up still runs, with the reason in `data["pruned"]`.

Held by `tests/test_artefact_bounds.py` (the bound bites; an unbelieved old capture goes **and** a
cited one stays, both directions; the ceiling refuses; `..` and a symlink are refused; a missing
directory is a named absence, not `0 files`) and, against the real 4.7.2 binary,
`test_re_asking_a_question_under_new_seeds_does_not_grow_the_project_forever` — six seeds, the directory
never exceeds the cap, and both the capture this pass just wrote and `claims.json` are still there.

Why the real-engine test and not just the unit tests: `tests/lanes.json` bills that module `engine=41,
seat=38`, so the bound was proven where the captures are real bytes from a real boot. An artefact bound
verified only against hand-written fixtures proves the pruner and not the lane.

### 28. Somebody has to pay to ask twice: the experiment allocator, and the gauge it refuses to pay

Rule 26 made an unrepeatable cause unbelieved. It did not make anybody **re-ask** — `deep=true` runs two
arms under one seed, and no policy ever bought a second seed, so `causal-claims-repeatable` could only fire
when two seeds happened to collide. Meanwhile three lanes held separate boot budgets
(`causal_probe_per_run`, `abduction_probe_per_run`, QA's own pass) with **no comparison between them**: a
run could spend its one permitted probe on a fresh curiosity while the falsified rule that breaches the
commit bar at *both* levels sat unmeasured. That is §3.3's allocation problem, and it is now a data
structure: `core/agenda.py`.

Each candidate is `(gain, cost tier, the one instrument that can settle it)`, read off the artefacts on
disk. Four rules, all asserted in `tests/test_agenda_lane.py`:

* **Only the artefacts propose.** An item exists because a capture says a measurement is missing: a claim
  believed on one sample, an open refutation nobody has re-run since the bytes changed, a queued question
  nobody has asked. No artefact, no item, and the answer is a sentence — not a measurement to buy. A
  generator that invents work because work looks idle is the failure rule 18 already names.
* **The tier is the constraint; gain only breaks ties.** Free work is never preempted by heavy work, and
  the box itself (`SparkPlan`, sampled at the moment of decision) says whether an `engine` pass may start.
  A refusal names the probe that produced it (`MemAvailable 8.2 GiB …`), because a bare no sends the loop
  to retry the same call. A host probe that could not be read **refuses the heavy kind** — blind is
  allowed, fatal is not.
* **Bounded repetition, and the up-to-date check.** Two spends on one target is the CrashLoop shape: the
  third is refused with a persisted reason naming `NEEDS_OPERATOR.md`. A rerun against **unchanged bytes**
  is refused outright — the same experiment is not a second opinion — while *unknown* bytes never refuse
  anything (absence is unknown, never drift). The receipt is written **before** the boot, so a spend whose
  engine pass raises is still a spend the bound can see.
* **A gauge that contradicts itself is not worth another boot.** Same protocol + same bytes + same seed +
  two answers is rule 26's instrument fault, and the agenda refuses causal spend while it stands — for a
  bounded `causal_gauge_quarantine_s` (default 1800 s), because an unbounded gate is the failure this box
  refuses everywhere (`safety/gpu.py`, `stuck_*_caps`, rule 22's quarantine). Expiry lifts the refusal and
  erases nothing: the fault stays in `.gamebuilder/causal_gauge.json` and in the repeatability table for a
  person to read.

What it can never do is *adjudicate*. `tests/test_agenda_lane.py::NeverGatesTests` scans every gate,
ledger and chip for an import of `agenda` (and the reverse, for a reach into `quality`/`evidence`/`registry`),
and the lane runs **outside** the commit veto list beside the abductive lane: a bug in a ranking function
must not be a new way to stop shipping. `_agenda_owns_probe()` is why one allocator matters — with two, the
ordering is a lie; with the switch off, the abductive lane keeps the probe budget it always had, so
`agenda_lane=False` is a real off and not a new dependency. Gains are **ordinal**, documented per item
(an open refutation is worth most because it blocks the bar at both bars; a new question is capped at 1.2
so it can never outrank a believed cause), and the boot is billed `supervisor:agenda` with the seat sampled
around the call — unknown when the gate could not answer, never a confident 0 (rule 15).

**The priors are priors, and the ledger is allowed to overturn them** (`YIELD_MIN`, `YIELD_TRIES`). The
first version ranked by hand-set numbers — a taste with a float on it, and the paper's own §3.3 asks for
allocation by *expected* gain. So `Agenda.reconcile()` now reads the artefacts after the fact and books
each spend against what the bytes say: a re-ask is credited only if a capture **newer than the boot** made
the claim `reliable` (either way — `contradicted` is a win, because buying "do not believe this cause" is a
result); a rerun is credited only if the refutation was settled **after** we paid (`settled-before` is a
wasted boot, and `reproduced` is not a win, because crediting it would teach the allocator to keep measuring
a defect nobody has fixed); a probe is credited only if a capture *answered* it (`answered_questions`), not
merely asked. Three details that are each a bug prevented:

* the tool's own `ok` never enters the tally — a pass that reported success and settled nothing is
  `no-sample`, and the boot is said to have bought silence;
* a non-win may be **re-checked** up to `YIELD_TRIES`, because reconciling a minute after the boot, before
  the capture landed, would otherwise stamp "silence" on a measurement that answered an hour later; a win
  is final;
* yields are keyed on a per-spend `sid`, not a timestamp — two boots for one question in the same tick are
  two boots, and keying on the clock reported one result for both, flattering the allocator exactly where a
  bound should squeeze it.

The weighting is deliberately blunt (`gain = base × (0.5 + rate)`, unknown below `YIELD_MIN = 3` outcomes,
where the prior stands and *says so in the item's own `why`*), because it is an ordering and not a
probability — and the auditable part is the sentence: `0/4 of the boots bought for close-counterexample
moved a belief (rate 0.00 → ×0.50)` reaches the feed, the journal (`agenda gains: …`, rendered once for both
listeners) and the closing cost block (`agenda gains … moved a belief, 3 bought silence`). Held by
`test_the_allocator_learns_which_measurements_actually_pay_off`, which is the mutation pair: four wasted
reruns and four paid-off re-asks must put the re-ask first (the prior says the opposite), and the reverse
history must restore the prior's order.

Proven against the real 4.7.2 binary in
`test_the_measurement_the_allocator_chooses_is_one_the_engine_will_actually_run`: the item taken from the
offline table is handed to the engine with its own scene/frame/claim bytes, it is not a `protocol-drift`
refusal, and the payoff is checked where belief actually lives — the repeatability table flips to
`reliable` and `docs/MODEL.md`'s card puts the claim in its held column. An allocator whose chosen
measurement the instrument refuses is worse than none: the boot is billed and the loop learns nothing.

### 29. The diversity lane: what the loop looked at is a measurement, and self-narrowing is said while the run is live

§3.5's warning about the outer loop is the one failure of an unattended factory that no existing ledger
could see: "without extrinsic incentives or explicit diversity constraints, closed-loop systems may
**self-narrow**, converging on locally familiar patterns rather than exploring the wider space" — and from
inside, every step was locally rational, so nothing looks wrong. `run_metrics.jsonl` said how much a run
spent and `core/agenda.py` says what the boots achieved; **nothing said what they were pointed at**. A run
can bill honestly, ship features, and have forced one node property on one scene for twenty hours.

`core/diversity.py` reads the artefacts the other lanes already wrote (`.gamebuilder/perturb/`,
`.gamebuilder/spec/`, `agenda.jsonl`, `run_metrics.jsonl`) plus the shared offline scan, and reports
**attention**: levers forced ×count, observables sampled, scenes, seeds, oracles. Powers: one feed line
while the run is live (`GameFactory._diversity_lane`, outside `hard`), one row in the closing cost block,
one `run_metrics.jsonl` record. Nothing more, and that is asserted three ways in
`tests/test_diversity_lane.py`: no gate/bar/ledger/chip/scope imports it; its own imports are scanned
**line by line** (a scan over the whole file would "pass" because the docstring is full of the words for
what it promises not to touch); and `factory.py` — the one module licensed to import it, because it is the
one that speaks it — is checked to keep `dv.report()` inside `_diversity_lane`, with no `hard.append`,
`out.status`, `out.error` or veto anywhere in that body.

The thresholds are the content, and each fires only on a *habit*:

* `MIN_BOOTS = 6` — three boots on one lever is a focused investigation, not a pattern; below the floor
  the module says nothing at all (`test_three_boots_on_one_lever_is_a_focus_not_a_habit`);
* `CONCENTRATION = 0.8` with ≥2 distinct levers absent → "`12 of 12 perturbation boots forced one lever
  (`Player.pitch_scale`)`", stated as a count so a person can check it in the artefacts;
* `COVERAGE_FLOOR = 0.15` of the **forceable** table (the abductor's own `levers()` definition, not a second
  vocabulary) → "1 of 12 forceable levers have ever been forced";
* one seed across ≥6 forcing boots, and one scene while others exist, each with their own sentence;
* `test_a_run_that_spread_out_is_not_called_narrow` is the other direction — a threshold that fires on
  healthy behaviour turns the one line that carries a finding into noise, and the file refuses that.

**Absence is unknown here more strictly than anywhere else.** No capture directory, no scan, an
unreadable `project.godot` or a torn artefact each produce a `missing` line, and the coverage figure
becomes `None`, printed as `coverage unknown (no scan denominator)`. With `scan=False` the coverage
sentence is *forbidden* even when 12 of 12 boots hit one lever (`test_no_scan_means_unknown_never_an_-
accusation_and_never_a_percent`) — a missing denominator must never become an accusation, and the habit
the artefacts do prove is still said. A `claims.json` in the capture directory is not a capture either;
counting the lane's question list as an observation would inflate every coverage number by the size of the
plan.

It may **never staff work**. "You have not looked at the rest of the game" is not a feature with an
instrument, and queueing boot-buying jobs because a counter looked narrow is rule 18's invented work in a
productive costume; the allocator, which does spend, is where a diversity term would belong *if* one were
ever justified, and it is not — so `observe()` writes one record and creates no file
(`test_it_staffs_no_work_and_queues_nothing`). The record exists so the sentence survives the terminal:
`{"ev":"diversity","distinct_levers":1,"forcing_boots":9,"forceable":null}` is checkable afterwards, with
`forceable` staying `null` rather than 0 (`RunMetrics.note` is the append that no summary reads, which is
what makes it safe for a lane that measures attention).
**And §3.5's named antidote is applied where it is free.** The paper's cure for self-narrowing is "explicit
diversity constraints", and the tempting version — a diversity term in the gain — would spend the operator's
GPU on novelty, which is exactly what §3.3's cost constraint was imported to stop. So `Agenda.decide(...,
attention=…)` takes the attention report and uses it **below** gain, as a third sort key
(`tier → gain → how worn the lever is → kind → target`): among the questions the loop was already going to
pay the same price for at the same measured payoff, the one about the part of the game it has not been
forcing goes first. Four assertions hold the line, in `AllocatorTieBreakTests`:

* the untouched lever wins the tie (`Player.shield` over the property forced 11 times);
* **the tie-break never outranks measured payoff** — give the worn item gain 3.0 against a fresh 2.0 and the
  worn one still goes first, `diversified == 0` (this is the mutation check for "diversity became a bonus");
* the tier stays a constraint: a worn `light` item beats a fresh `engine` item, so diversity cannot buy a
  boot while free work waits;
* `attention=None` (or an empty report) leaves the order byte-identical and reports 0 — unmeasured must not
  read as "never touched, therefore prefer it", because that would let an absent report outrank evidence.

The count is *promoted over a worn peer*, not "its slot moved": when two items swap places the honest figure
is **1** boot sent to fresher ground and one delayed, and `summarise()` prints that number in the feed line
(`agenda: 2 measurement(s) bought (reask-cause), 1 sent to fresher ground`). The read itself is shared —
`GameFactory._attention()` reads the project once per feature and hands the same object to the lane that
speaks it and the allocator that ranks with it, asserted by counting `dv.report(` occurrences in `factory.py`
(two reads of "what has the loop looked at?" is two answers to one question).
### 30. A gauge that never moved may not accuse **or** acquit: every experiment needs a positive control

§3.2's measurement-validity rule, in the direction the lane had not applied it. The counterfactual judge
has always checked the *lever's* gauge before an accusation — `applied`, and the read-back leaving the
value it already had — so "nothing changed" from a lever that could not move never refuted the game. What
it did **not** check was the *observable's* gauge. A claim "changing gravity leaves `hud_version`
unchanged", where `hud_version` is reported every frame and never once differs, came back `held`; so did
`("change", frozen)` come back `refuted`. Both arms, both instruments, the whole capture: one value. That
is not a measurement of an invariance, it is a constant, and the loop was committing explanations and
opening counterexamples on the strength of it.

`counterfactual.NO_DIFFERENCE` is the whole rule: the verdicts that rest on *"there was no difference"* —
`("unchanged", HELD)`, `("change"/"increase"/"decrease", REFUTED)`. Those, and only those, require
`capture_resolution()` to show that the instrument emitted **more than one distinct value** for that
observable anywhere in the capture. A verdict that *saw* a difference is its own proof of sensitivity, so
the rule never touches it — `test_a_refutation_the_instrument_earned_still_stands` is the mutation check
that keeps it that way, and `test_a_frozen_gauge_never_hands_out_a_pass_in_either_direction` the one that
keeps the positive direction honest.

Four details that are each a bug that happened:

* **resolution is per bag** (rule 25). The game confessing that `score` swung 0→9 does not lend
  resolution to the sampler's reading of the same name; if the verdict is judged on the node, the node's
  values are what must have moved (`test_a_confession_does_not_lend_its_resolution_to_the_instrument`).
  Two instruments flatly *disagreeing* is caught earlier, as a contradiction — this is the quiet case.
* **the control may come from anywhere in the capture**: one claim that must move `score` lets another
  claim be credited with "`score` did not move under this lever" — the classic paired design, and the
  reason the wording of the hint tells the designer to pair them
  (`production.causal_claims` now says so: an invariance with no control comes back `inconclusive` and is
  charged as untested). The game moving the fact during ordinary play is itself a control.
* **the name comes from the claim, not the harness's echo.** The first draft read the record's
  `observable` field; an echo that omitted it made every gauge look frozen and refused a whole run's
  verdicts on that silence. Same lesson as rule 22's `scan=None`: an artefact's absence is not evidence.
* **it is `inconclusive`, never a veto.** The game did nothing wrong when the *experiment* was designed
  without a control, so `GameFactory._causal_state()` charges frozen-gauge claims to
  `causal_unmeasured` — one gate, three named causes (`causal-claims-tested`, `aaa=aaa_only`: a note at
  `slice`, a breach at `aaa`) — and never to `causal_refuted`, which vetoes commits at both bars.
  `test_the_bar_charges_it_to_untested_and_never_to_the_veto` asserts both halves, including `sc.ok` at
  the default bar: honesty machinery that blocks shipping over a bug in the loop's own experimental
  design is just a new way to stop completing features. The engine test asserts the same thing from the
  other side: `CausalLedger.open()` stays empty and the model card puts nothing in `held` for the frozen
  observable.

`summarise()` counts them as `frozen_gauge`, separately from `inconclusive`, because the fix is different
— an inconclusive from a stuck lever is fixed in the scene, one from a frozen observable is fixed in the
design. `attribution()` says it too ("every sample this instrument produced was `4.0` — nothing about it
can be distinguished, so no verdict about it is credited"), because a minimal sufficient representation
assembled while half the gauges are frozen is a reduction over half the measurement.
### 31. Two levers at once: the four-arm design, because a one-variable lane is not merely weaker, it is wrong

§3.3's controlled perturbation taken literally. `property_effect`/`setting_effect`/`input_effect` move
**one** variable, and for one class of mechanism that is not a weaker instrument but a *misleading* one:
if the combo only counts while the pitch **and** the assist are both on, then each lever tested alone
reports a flat zero, the claim is refused, the lever is dropped from the model as "not a cause", and the
reduction that follows is a tidy list of two mistakes that look like parsimony. `factorial_effect` is the
kind that cannot be written out of existence: four arms — untouched, A, B, both — under **one** seed, one
schedule and one engine boot (the boot is what costs, not the arm, which is the only reason a four-arm
design is affordable here at all).

`_interaction()` is the one judge, and everything reads it (`counterfactual` verdicts, `attribution`
notes, `model.Belief.interactions`, the card's `**pair**` row). It classifies by what was *seen*, never by
a fitted effect size — the honest buckets are `synergy` (neither half moved it, the pair did), `cancel`
(each half moved it, the pair did not), `additive`, `carried` (one lever is the cause and the pair added
nothing) and `none`, each with its own sentence. `moved()` is `_compare("change", …) == HELD`: a second,
looser notion of "moved" would be a second judge, and this project has been bitten by those three times.

Five rules, each a bug that happened or a trap that was tested:

* **exactly two factors, and two *different* ones.** One is the plain kind (`_one_factor` says which),
  three is eight arms nobody agreed to pay for, a repeated factor is "an interaction between a lever and
  itself", a factor that sets the very name the claim is about is moving the ruler it measures with, and a
  factor may not itself be a `factorial_effect`. The nested `factors` list and the flat `node2`/`property2`
  /`value2` spelling (the design's strict json_schema is all-strings) **fingerprint identically** — the
  flat lever fields are dropped from `args` once the factors are built, or one experiment would be counted
  as two hypotheses in the ledger.
* **an incomplete design is refused, not downgraded.** A capture missing the `b` arm produces
  `inconclusive` naming the missing arm — three arms cannot say whether the pair interacted, and reading
  it as a two-arm test is how an unfinished experiment becomes a verdict about the game. Same for an arm
  whose lever would not move: the judge names *which* lever (`the \`b\` arm never landed`) and tells the
  engineer to fix that one lever, because "the engine refused the intervention" is a fact about the gauge.
* **`applied` is an AND over the factors**, and it is computed per arm from each factor's own read-back
  (`parts[i]`), not per claim. The harness applies project settings **before** the scene is built and node
  properties **after** it exists, so a mixed pair (a property and a setting) has two timings in one arm:
  the first draft had one `early` flag for the whole arm, which would have called `_apply` on a `null`
  game for the property half — a crash wearing an optimisation. Factors therefore keep their slots in
  `parts` and are filled at their own moment (`_apply_subset` / `_roll_up`).
* **rule 30 still applies to the pair.** A factorial about an observable that never emitted more than one
  value is `inconclusive` with `no_positive_control`; `test_the_same_lever_alone_cannot_even_accuse_which_-
  _is_the_point` is the whole argument in one fixture — one lever alone does not even get to *refute*, and
  widening the same experiment to the pair is what makes the fact knowable.
* **it is instrumentation, not a gate.** Nothing in `_interaction` can make a feature pass; the verdict
  for the claim comes from `_compare` on `ab` vs baseline exactly as a plain claim's does, so a pair
  cannot launder a commit. `paired_effects` is a count on the card, and the reduction section says out
  loud that dropping either half loses the effect.

The vocabulary is still the parity test's: a new kind must be *executed* by `gb_perturb.gd`, so
`HARNESS_ARGS["factorial_effect"]` pins that the harness really reads `factors` plus each factor's
`node`/`property`/`value`/`setting`/`action`. `production.CAUSAL_FIELDS` carries the `2` variants, and the
design prompt tells the model when to ask for a pair (a mechanism that plausibly needs two levers) rather
than letting it discover the interaction by accident.
### 32. A run that stopped measuring mid-rise may not accuse: the frame budget is not an experiment

§3.3 asks *which* parameters and state variables are most responsible — a question about **time scales**
(Hodgkin–Huxley → FitzHugh–Nagumo is the paper's own example: reduction by separating them). The lane
had only ever asked *whether*: `_compare` judges extremes (max-vs-max, min-vs-min), so a fact climbing all
the way to the last sampled frame and a fact that never moved share a number. The consequence was not
mere imprecision, it was a **false veto**: `("increase", REFUTED)` breaches `causal-claims-falsified`,
which blocks a commit at *both* bars — so a loop whose `frames` argument was too short could refuse to
ship a correct game, and did so confidently.

`counterfactual.censorship()` is now the one judge of the case, and it is arithmetic on the arm's own
samples, never an opinion: the last `CENSOR_TAIL` steps must **each** move in the predicted direction (an
oscillation is noise, not an end-rate), the run must be numeric and at least `CENSOR_TAIL + 2` samples
long (a 3-sample arm is *unknown*, which censors nothing), and at the measured end-rate the tolerance (or
the `expect` threshold) must be reachable within `CENSOR_MAX_EXTRA_FRAMES`. Everything else stays
`refuted`, said as inert — *"still moving" at 0.01/sample against tolerance 2 is no effect*, and the
bound is what keeps this from becoming an escape hatch out of every red verdict
(`test_an_effect_too_slow_to_ever_cross_is_inert_and_says_so`, `test_a_measurement_that_ran_to_the_end_-
_is_still_a_refutation`, `test_an_oscillating_fact_is_not_flattered_into_a_trend` are the three mutation
checks).

Four rules that make it safe to have:

* **it only ever withholds an accusation.** Only `state == REFUTED` on a *positive* prediction
  (`increase`/`decrease`/`change`/`above`/`below`/`equals`) is reconsidered, and only into `inconclusive`.
  A `("unchanged", REFUTED)` — "a change happened when it should not have" — is a fact the instrument
  *observed*, and is never censored. `_compare` itself is untouched, so the definition of each
  prediction still lives in exactly one place; this is a veto on issuing an accusation, not a second
  verdict scheme (rule: one judge).
* **the raw series comes from the bag the verdict was judged on.** If the harness's node reading decided
  the claim, `observed` is what must show the trend; the game's confession cannot manufacture a trend that
  the instrument did not see (rule 25's separate bags, applied one level down).
* **the projection rounds up, never down.** `3.0 / 0.2` through the float rate actually measured is
  15.000000000000002 → **16** samples. One frame too many costs a frame; one too few puts the loop back
  in the position of accusing on an unfinished run.
* **it is charged to untested work, never to falsification.** `_causal_state()` puts censored claims in
  `causal_unmeasured` and keeps them named in `causal_censored` as well, so
  `causal-claims-tested` says *"cut short by the frame budget: X, Y were still moving at the last sampled
  frame, so the run is too short to accuse anything (ask for more frames)"* — a note below the AAA bar, a
  breach at it, and `sc.ok` at the default bar. `test_the_bar_charges_a_short_run_to_untested_and_never_to_the_veto` holds both halves. The three untestable causes now have three named fixes: a lever that will not
  move is fixed in the **scene**, a frozen observable is fixed in the **design**, a censored rise is fixed
  by asking for **frames** — which is why `summarise()` counts `censored` apart from `inconclusive` and
  `frozen_gauge`.

The engine test is the one to reread when this feels over-engineered
(`tests/test_counterfactual_engine.py::CensoringEngineTests`): a counter that rises 0.01/frame is
`inconclusive` + `censored` at 42 frames and `held` at 60, on the same bytes and the same seed — with
`CausalLedger.open()` empty in between, because the loop may not staff work against a game for its own
short attention. **Known limit, deliberately not papered over:** censoring reads a *monotone* tail, so a
mechanism that steps every tenth frame is not rescued by this lane (the tail is flat and the verdict
stays `refuted`); the honest answer there is a longer run, not a looser trend test.
### 33. The larger loop: a rejected hypothesis is re-asked when its bytes are gone, never when it is merely unpopular

§3.5 names the capability the feature pipeline structurally lacks — "identify contexts in which rejected
or marginal hypotheses acquire new explanatory relevance" — and the failure it is aimed at is a loop that
staffs fresh questions while its own rejected ideas sit unexamined forever. `Roadmap.revive` had always
covered *features*; a refuted *causal claim* had no such door, so one bad afternoon's experiment could
bury a mechanism for the life of the project.

`agenda` gained the kind `revisit-refuted` (engine tier, budget `autopilot.agenda_revisit_per_feature`,
default 1 per feature). The word "revisit" is doing work: it re-runs **the registered question, byte for
byte** — same claims from `verdict.detail.args`, same `scene`, same `frames` — under a fresh deterministic
seed. It is not allowed to design an experiment, and if the capture cannot reproduce the intervention it
refuses rather than inventing one (`refusing to re-ask a question whose bytes the capture cannot
reproduce`).

Two conditions must be **measured**, both from files, or nothing is proposed:

* the observable still has **no explanation** — no `held` verdict for that name anywhere on disk
  (`explained` is built from every capture, not the newest one, because an explanation from an older
  experiment is still an explanation); and
* the bytes the rejection was earned against are **gone** — the capture's `subject_fp` differs from
  `counterfactual.subject_fingerprint(project)` right now.

Everything else is a refusal that is *said*, not swallowed: same bytes ⇒ *"re-asking it now would be a
recalibration of an answer we already have"*; missing `subject_fp` on either side ⇒ *absence is unknown,
not a changed ontology*; the gauge quarantined (rule 22) ⇒ no revival on an untrustworthy instrument; and
one revisit per hypothesis **per set of bytes** — which is why the item's `target` is
`{claim_id}@{subject_fp[:12]}`: an unrelated earlier revisit cannot satisfy the cap, and the cap cannot be
reset by re-spelling the same question.

Three things keep it inside the honesty discipline:

* **the boot is judged by whether the rejection survived.** `reconcile()` yields `re-explained` (a win),
  `still-refuted` (**not** a win) or `no-sample`. The prior is ordinal — 1.6, below `reask-cause` and
  above `probe-hypothesis`, on the argument that recovering an unexplained fact is real gain and that this
  is also the coin flip of the lot — and measured yields override it, so a kind that keeps re-refuting
  stops outranking a kind that keeps moving a belief.
* **the plan is data, never a trigger.** Only the *subject*'s bytes re-qualify a question. A re-plan with
  unchanged code is the same experiment, and paying for it again would be a recalibration dressed as
  open-mindedness (the same reason `Protocol.fingerprint()` excludes project bytes and
  `Plan.fingerprint()` excludes cost).
* **it may pay, queue, bill and speak — nothing else.** `RevisitCannotAdjudicateTests` asserts that
  proposing and spending leaves the model card's `held` lists and `CausalLedger.open()` untouched, and
  `NeverGatesTests` still forbids any gate, bar, ledger or chip from importing `agenda`. A rejection is
  lifted by a new capture that stops reporting it, exactly as rule 26 has always had it; the allocator's
  only lever is whether to buy the boot.

`gamebuilder factory` prints `agenda revisit: <claim>@<bytes> under seed <n> — …`, the spend is billed to
the team's cost block like any other engine pass, and the reconciliation row lands in `.gamebuilder/agenda.jsonl`
where the yield statistics — and a person asking "what is it spending boots on?" — can read it back.
### 34. The cycle's own clock: §2.4's phase accounting, and the refusal to answer the question it cannot answer

§2.4 is not poetic about this: it asks for "fine-grained quantification of discovery time, interaction
overhead, and error propagation across these stages", writes the loop as
`T = T_obs + T_hyp + T_exp + T_eval + T_int` plus a hybrid coordination term `C_int`, and makes the
open problem empirical — *when does automation stop accelerating*, given that "in interpretive domains
`C_int` may dominate the loop, turning potential acceleration into drag". §4 repeats it: "determine when
the interaction cost `C_int` turns from synergy to friction". The loop billed itself per role and per
feature and still could not answer either question about itself.

`core/cycle.py` is the attribution: an offline read of `run_metrics.jsonl` (which already carries
`wall_s`, `tokens`, `reads`, `engine_passes`, `box_tools`) plus the steering receipts
(`.gamebuilder/steer.jsonl` / `.delivered`, which already carry `ts` and `at`). It produces the six phases
— the paper's five plus **`construct`**, declared rather than smuggled in: the scientist of §2.4 does not
have to grow the crystal, a loop that builds games does, and folding implementation into "experiment"
would make the dominant phase a lie about the wrong thing.

Four rules, each the shape of a bug this repo has already been bitten by:

* **a boot belongs to the tool that took the seat, never to the session's job title.** `box_tools` is the
  only honest key: a QA session that ran `godot_cli_screenshot` paid for an *observation* and a session
  that ran `godot_cli_perturb` paid for an *experiment*, whatever the role was called — the name-based
  billing bug of rule 15, one layer up. Undifferentiated `engine_passes` fall to the session's own phase
  only when the row names no tools at all, which is the recorded truth rather than a guess.
* **an unattributed second is a named second.** An unknown role lands in `unattributed_s` with its name,
  and an unmapped tool produces *"the tool table is stale: … add them to TOOL_PHASE — this lane reports,
  it does not guess"*. `test_every_seat_taking_shipped_tool_lands_in_a_phase` asserts it against the whole
  shipped table via `tests.test_tool_scope.universe()`, the same parity discipline as `chips.TOOL_SAY` and
  `HARNESS_ARGS`.
* **absence is `None`, said.** No run log ⇒ "the cycle is unmeasured, not free", and `lines()` prints
  nothing at all; a phase with no sessions has no seconds, not zero seconds; an endpoint that reported no
  usage leaves the phase's tokens `None` and counts `unknown_tokens`.
* **`C_int` is two claims, not one.** The receipts line (`operator input: 4/6 note(s) heard, C_int ≈ 40s,
  median 20s to be heard`) is a measurement and prints whenever the receipts exist; the paper's own question
  (`human-in-the-loop: …`) is refused below `MIN_FEATURES = 5` with the sample named — an n of two is a
  story. The rows carry different prefixes precisely so nobody reads the measurement as the verdict.

It is instrumentation, never a gate, and that is structural rather than promised: the module imports
stdlib only, and `NeverGatesTests` scans `quality/acceptance/evidence/circuit/livelock/insights/lessons/
roadmap/factory/protocol` for an import of it. The single consumer is the closing cost block
(`report.cost_lines(..., cycle=...)`), which degrades silently — a display line may not cost a run, and a
stand-in factory with no workspace has no cycle to report and no cycle to invent.

One limit is printed rather than hidden: a session's wall time is attributed whole to its role's phase
because the run log does not record where *inside* a session the minutes went. Only its boots are split
per tool. Inventing the intra-session split would be inventing a measurement.

### 35. The architecture lane: a module contract before the code, four gates, and a loop that re-drafts instead of stopping

The loop designed a *game* (`core/production.py`) and then let five amnesiac roles invent their own
architecture: which script owns the score, who handles each action, what may call what. The operator's
requirement is the motto of this lane — *a full architecture document before implementing, the
architecture reviewed before it passes, enhanced while implementing, "redefine till arch is ready
without stopping"*. `core/architecture.py` is the lane, `tools/arch.py` its two agent doors. These hold,
and each is asserted in `tests/test_architecture_lane.py`:

* **Enforceability or refusal.** `validate()` accepts a field only when an existing instrument can fail
  it: `godot_project.scan_project` for a `res://` module, its parsed `[input]` for an action, the file's
  own text for an `api` function or a signal, `state_owners` for "exactly one module writes this", the
  shipped registry for a `verify` command, and the plan for a milestone/scene. An empty contract list, a
  second owner for one state value, a purpose that is not a sentence, a base class nobody declared, a
  case kind outside `VOCAB` (`happy|edge|fault|race|security`) all come back `architecture-invalid`
  naming the field — never coerced into something plausible (the `art_direction` discipline, one level up).
* **One judge of *ready*.** `ReviewReport.ready` is *all four* verdicts `pass`; a missing verdict, a
  duplicated reviewer, or a gate whose own code raised comes back `unevidenced`/`gate-fault` and costs
  another draft. Silence about the architecture must never ship a document unheard — the same
  fail-closed rule as `factory.ReviewerConsentTests`. The four gates each say something different and
  each is asserted **both ways** (the defect caught, and the healthy document not accused):
  `coverage` (every promised system/scene/action/saved-thing has an owner, every rule the design states
  is reported by some module), `enforceability` (a module with no api, no signal, no owned state and no
  runnable oracle is a paragraph), `feasibility` (dependency cycles named with both files, a god-module
  that owns everything, a promise this one-GB10 box cannot keep), and `failure-paths` — the unhappy half
  the operator asked for: a module that reads a file owes the day it is missing, one that handles input
  owes never-pressed and held, one that owns state owes the same-frame race.
* **Drift is two-directional, and unknown is an answer.** `drift()` reports a module the document names
  that the disk does not have **and** a script on disk nobody declared; an `api` function the file no
  longer defines; a dependency the file never mentions; a `forbidden` boundary the code crossed; a
  handler that never asks the engine for its action; and — the case the whole table exists for — a
  module that claims to own a value but neither declares nor writes it (a bare *mention* is not
  ownership). `tools/gb_eval_gen.gd` and the rest of `godot_project.SKIP_FILES` are excluded by the same
  parity assertion as rule 19's `SCRATCH_FILES`: an eval pass between two reviews must not read as the
  author having rewritten the game. An unreadable project returns a `scan-unreadable:` row, **not** an
  empty list — "no drift" from an instrument that could not read the project is the confident zero, and
  here it would also have been a citable amendment receipt.
* **Enhancing the document mid-feature is allowed only against a measurement.** `apply_amendment()`
  refuses `amendment-unexplained` (a 20-character sentence a reviewer could disagree with),
  `amendment-untriggered` (no `drift()` row, captured artefact or captured error cited), and
  `arch-weakening` (deleting a module needs the receipt that named it; a module still driving a scene or
  carrying a dependency edge is `arch-load-bearing` and cannot be lifted until the edge goes first).
  Accepted amendments get a **fresh** four-gate review — never the old one; a removed contract is
  `retired` with its reason and is never silently deleted. `.gamebuilder/arch_amendments.jsonl` is
  bounded, drops torn lines, and is read by no gate, bar, ledger or scope (import-scanned).
* **It may refuse, review, drift, amend, bill and speak; it may never pass, veto or widen.** The bar
  receives `arch_ready`/`arch_drift` as **fields**, and `quality.py` never opens the document (asserted:
  a bar that re-reads the JSON is a second judge of a verdict the four gates already rendered). The two
  gates — `architecture-documented`, `architecture-drift` — are AAA-only and live *outside* the commit
  veto list beside the diversity and abductive lanes: a document the loop failed to write or keep current
  is the loop's own gap, and rule 30's lesson applies — honesty machinery that blocks shipping over a bug
  in its own paperwork is just a new way to stop completing features. There is deliberately **no**
  `arch_author` tool: the design phase owns the document, and a role that could rewrite the contract it
  is judged against puts the author back in the judge's seat (rule 3's hole, one level up). The designer
  may read it and *propose in prose*; `arch_amend` is engineer-only and is in the designer's `deny`.
  Amendment prose is data: `scrub_names` on the way into any brief, `Agent.allow_only` untouched.
* **"Redefine till ready, without stopping" is a tested property, not a mood.** `refine()` re-reviews a
  stored document before spending a completion (a stored verdict is a claim, re-checking is free), keeps
  the best draft by a total order (`pass` count, then fewest defects — so two runs keep the same
  document), hands the four gates' own words to the next draft as its brief, and when the rounds run out
  **escalates and carries on**: the reason goes to `NEEDS_OPERATOR.md` through the livelock ledger (the
  single writer, rule 15), never an exit (rule 18). The inner loop is bounded by
  `autopilot.arch_review_rounds`; the outer loop is *not* — every feature boundary calls
  `factory._architecture_lane`, which speaks one line per finding per run, writes one `run_metrics.jsonl`
  record, and spends `arch_redraft_per_feature` drafts. `--dry-run` designs with `client=None`.
* **It bills itself.** The session-level design is `role=architecture` in **the team's own ledger**
  (tokens unknown, never 0, when the endpoint sent no usage block); a per-feature re-draft is
  `supervisor:architecture` with the same rule. A cost block that printed `0c` for a phase that spent
  completions is the confident zero this repository has refused three times.
* **Tests**: `tests/test_architecture_lane.py` (105 tests — validation refusals, one pair of assertions
  per gate, `unevidenced` ≠ ready both ways, drift both directions plus scratch parity, the amendment
  receipts and the spent budget, the never-stops loop and its escalation, the lane's power, the two bar
  gates, the supervisor lane's one-line-per-finding and its draft budget, and the two tools called
  through the real registry). `tests/test_tool_scope.py::RoleShapeTests` came out of this lane's own
  bug: one extra `",` in the middle of QA's brief made the rest of that prose the *second positional
  argument* — `needs` — so QA "needed" a 900-character sentence, the capability probe refused it, and QA
  was skipped for every feature of every run while the suite stayed green. The types of
  `allow`/`deny`/`needs`/`brief` are now a gate, as is "every granted or refused tool is one the lanes
  actually ship".
* **An answer the token cap cut off is not "prose"** (`snake_03122026`, 2026-12-03). The model
  answered a real `{"title": "Neon Grid Snake", …}` three times, each cut mid-string by the 4000-token
  default of `ask()`; every draft was filed as `came back as prose, not JSON`, the run shipped the
  *fallback* contract, and the terminal printed `READY — 4/4 gates` over a document nobody reviewed.
  `finish_reason=length` now names itself and its remedy (`hit its N-token cap mid-document … this
  one is not evidence the model answers in prose`), and `refine` doubles the ask — bounded by
  `ASK_TOKENS` → `MAX_ASK_TOKENS` — because this box is short of neither memory nor tokens; the cheap
  thing on it is a wrong verdict. The mutation pair pins that a *genuine* prose answer keeps its own
  wording, so the cap message cannot quietly become the catch-all that swallowed the bug.
  `ArchOutcome` now separates `refusals` from `problems` (receipts) from `notes`, and `headline()`
  is the single renderer of all three: autodiscovery used to print the same `problems` list twice —
  as `dropped:` for refusals and `refused:` for receipts, six lines for four facts. One fact, one
  voice, one label, once (rule 20), with a repeated refusal carrying `(×N)` rather than clones.

### 36. The decision lane: an accepted ADR before the code, and a bar that can tell a decision from a caption

Rule 35 made the *shape* falsifiable; the question that survived it was "why is it shaped this way", and
the only place it could be answered was a commit message written after the fact. `core/adr.py` is a
required artefact in the same family as the evidence ledger and the acceptance report: an accepted
decision must exist for a code path **before** anything writes to it, and the commit is scored on whether
that decision predates the bytes. These hold, and each is asserted in `tests/test_adr_lane.py`:

* **the gate is the write, not a paragraph.** `Agent._adr_gate` refuses `fs_write`/`fs_edit`/
  `godot_cli_scene`/`godot_cli_resource` on a code path no *accepted* record covers, before the tool is
  dispatched — the same seam as `read-first`, so a human driving the shell meets it too. `kind
  =adr-missing`, and the hint names the one call (`adr_write`) that unlocks it. `circuit.REFUSAL_KINDS`
  counts it as a decision, not a broken box.
* **a gate with no door is a wall, not a gate.** A session whose toolkit cannot author a decision is not
  gated: the engineer holds `adr_write`, the designer/QA/reviewer deny it, and the check is against the
  **registry** (what the session can call), not the scope list. The commit bar scores the register either
  way, so turning the gate off hides the refusal and not the fact.
* **absence is `unknown`, never `covered`.** No record is not an approved record (the fail-closed pair,
  asserted in both directions); a `proposed` record gates a write without licensing one
  (`adr-unaccepted`); a record the store could not parse answers `unknown` naming the file — the loop
  will not guess whether its decision is inside something it could not read (rule 22's state).
  A non-code path (`docs/**`, `project.godot`, `.godot/**`, `.import` sidecars) is silent: a gate that
  refuses a screenshot for lack of an ADR is a broken gate, not an honest one.
* **currency comes from the filesystem, not from a memory of ours.** `coverage()` compares the deciding
  record's `decided_at` against the file's own mtime, because the disk is the witness that the code came
  first; a ledger of our own write times would be a second, contradicting account of the same event (the
  `budget.spend`/`metrics.role` lesson, one layer up). A file not on disk yet is *covered* — the write
  gate was the check, and refusing a brand-new file for having no mtime is refusing the thing the lane
  exists to allow.
* **the two gates are on two bars, and that split is the climbability rule.** `adr-missing` blocks at
  **both** bars (writing the record down is always still possible — the repair pass can do it with the
  evidence it has), while `adr-after-the-fact` breaches at **AAA only**: the bytes already exist, so the
  honest readings are "pay for the paper now", which the slice bar ships, and "say it before you build
  next time", which is what an AAA project is held to. Making the late-record gate blocking at the
  default bar would strand working code over the loop's own late paperwork — rule 19's wall.
* **the register is never pruned and never deleted.** Decisions are retired by `supersedes`/`superseded_by`
  with the successor named; a commit cites these records for the life of the project, so deleting one
  would turn "this change is justified" into a refusal indistinguishable from the box having lost the
  justification (rule 27's argument, applied to paper instead of captures).
* **the document is generated and the JSON is the truth.** `docs/adr/<id>.md` equals `render(record)`
  (asserted), and `save()` re-renders **from disk after the write**, so a page can never describe a
  record that failed to land. `fingerprint()` excludes the clock and the author: the same decision
  restated later is the same decision.
* **prose grants nothing.** An ADR that says "use `git_milestone` and `vision_inspect`" is a sentence,
  not a scope change; `Agent.allow_only` is untouched by anything in the register, and the bar receives
  the factory's `adr_*` fields as data — `quality.py` must not open `.gamebuilder/adr/` (import-scan
  asserted), because a second reader of the store is a second judge of one fact.
* **`safety.adr_required` is a real off,** like `read_before_edit`: friction, not safety — the model
  undoes the refusal by doing the work. The jail, the watchdog, the evidence gate and the GPU seat stay
  refusals whatever it says. With the knob off the bar's `adr_expected` goes false, because a gate whose
  instrument cannot run is a wall with no door (the `causal_lane`/`architecture_lane` precedent).

### 37. Order before code: the contract must exist before the first write, and the model keeps its own draft

A live run (`Workspace/snake_03122026`, 2026-12-03) made the whole thing concrete in one screenful. The
design phase wrote a plan with `scenes[1].path = "res://Main"`; the architecture phase inherited it,
`validate` refused the document, `refine` saved **nothing**, `arch_status` answered `missing`, and the
engineer wrote a feature nobody had designed while the terminal said only `NOT ready after 1 draft(s)`.
The lane was enforcing and losing; the operator saw a verdict with no address. Three rules, all asserted:

* **no contract, no code.** `Agent._arch_gate` refuses `fs_write`/`fs_edit`/`godot_cli_scene`/
  `godot_cli_resource` on a code path while the project has no `.gamebuilder/architecture.json`
  (`kind=arch-missing`, hint naming `arch_status`), at the same seam as `read-first` and the ADR gate.
  The order is contract → decision → code, everywhere, in the live loop.
* **a precondition must be satisfiable by construction, or it is a wall.** `GameFactory
  ._prepare_contract(feature)` runs before any authoring session is convened: the stored document (one
  small JSON read) → the injected drafter (may spend a completion, bounded) → `refine(client=None)`, the
  enforceable fallback. "There is nothing to build against" is no longer a state the loop can be in; if
  it still is, the reason is warned to the run log and escalated through the livelock ledger's single
  `NEEDS_OPERATOR.md` writer — which `_architecture_phase` now actually passes (`livelock=` was never
  threaded, so escalation wrote nothing, ever).
* **absence is the refusal; imperfection is the iteration.** A document that exists and has *not* passed
  its four gates is allowed — blocking it would contradict "re-draft till ready, without stopping" and
  the bar keeps scoring readiness. `safety.arch_required` is the knob, real like the other two.

The model gets the benefit of the doubt on **dialect** and none at all on **claims** (`core/adr.py`'s
discipline, one level up). `_repair_field` fixes what the engine's own naming rules make unambiguous —
`res://Main` → `res://Main.tscn`, `scripts/player` → `res://scripts/player.gd` — and `_rewrite_path_refs`
carries the renamed module through `state_owners`, `input_map`, `depends_on` and the scenes, because a
half-renamed contract contradicts itself worse than the refused one did. Every repair is a receipt in the
document's `problems`, printed by the feed as `arch refused: …` and written into `docs/ARCHITECTURE.md`:
a silent normalisation is the coercion this repository refuses everywhere else. An item that cannot be
*named* is dropped with a receipt (`_drop_blamed`, identity only — dropping a module over a thin
`purpose` sentence orphans the state it owns); a claim that cannot be **failed** is refused outright, and
the fallback is believed instead, with the model's refusal kept on the record.

Two more things the same log said, both fixed where they lived: the loop retried a prose answer zero
times (one bad answer burned every remaining draft, while a *dead endpoint* was billed for all three —
the two facts are now separated by the call's own billing: an endpoint that answered is asked again, one
that is down is asked once), and the cycle lane could not attribute its own architecture phase (`72s
unattributed … architecture`) while asserting `boots taken by  are attributed to no phase` — an
accusation with an empty subject, now printed only when there are names to print.

### 38. The engine answers for its own API, and the coder runs the lite test lane

The engineer was guessing framework signatures — arg counts invented, enum indices by taste, methods
borrowed from another class — while a tool hint had spent the whole life of the repo telling it
"`godot_cli_inspect` reports what this build really has". It does not: that tool reads the **project**.
Nothing answered `create_timer`'s arity, so the coder guessed and the box paid in red tests and rework
rounds. Also measured here before designing: **4.7.2 has no `--dump-api` flag** (`--help` has no `api`
entry), so the API table can only come out of `ClassDB` through a `--script` pass. Three rules, asserted
in `tests/test_api_lane.py` (a `box` module by measurement: `engine=4, seat=4`):

* **`godot_cli_api` is the build talking**, through `templates/godot/gb_api.gd` → one `GB_RESULT` line +
  the same bytes in `tools/gb_api_out.json`, dispatched through `GodotCLI._run` so the guard, the
  capability probe, the jail, watchdog admission and the **one GPU seat** are all behind it. Facts, not
  prose: arguments with names/types, **how many trailing arguments are optional**, return type,
  `hint_string` (so an enum's indices are arithmetic on the build's own table, the lighting lane's rule
  generalised), signals, integer constants, parent class. Inherited members included (`deep=True`) — a
  curated whitelist is the "wrapper makes it dumber" failure this tool exists to avoid, and the
  ToolSpec is `Tier.READ`, granted to engineer + QA only.
* **A class the model invented is refused with the names near it**, never answered as if real; a request
  that is empty, a path, or too many classes is refused **before any boot** (asserted with `_run`
  stubbed to record entry — a refusal must never cost a boot it could not learn from).
* **The cache key is the identity of what the answer depends on**: the binary's resolved path + size +
  `st_mtime_ns`, and the question. The version *probe* is deliberately not in the key — a lazily-warming
  probe re-keys the same question, and a blind probe makes two builds look like one. The previous run's
  `gb_api_out.json` is unlinked before the pass: a stale answer read as this call's is worse than none.

The same commit splits the testing lane the way the operator asked: **`Agent._test_budget_gate`** gives an
authoring session (`engineer`, `artist`) the lite lane — narrowed `godot_cli_test(only=…)` and
`godot_cli_smoke` unlimited, **one** unfiltered suite run per session (`kind=test-budget`, hint naming
`only=` and the smoke call, and `test-budget` in `circuit.REFUSAL_KINDS` so a refusal is a decision, not a
broken box). **QA keeps the majority and every certification**: its runs are unbounded, and
`factory._run_feature_rounds` still takes a capture only from `role == "qa"` — narrowing the author's
inner loop moved no verdict, no gate and no sha. An unfiltered run is an engine boot; the budget is
box economics, and the author still cannot ship a test file it never executed.

### 39. The paper lane: the loop writes up what it built, every claim cites an artefact, every absence is a threat

Rules 21–34 gave the loop instruments and rules 15–16 gave it ledgers; what it never produced is what
a researcher produces *from* them — a write-up with a system model, a method, results, and threats to
validity. `core/paper.py` renders `docs/RESEARCH.md` + `.gamebuilder/paper.json` from artefacts already
on disk (`.gamebuilder/perturb/`, `.gamebuilder/spec/`, `protocols.jsonl`, `agenda.jsonl`,
`run_metrics.jsonl`, `evidence.jsonl` plus the injected plan, contract, ADR register, model card and
open ledgers), regenerated at session start and at every feature boundary — **no engine, no GPU seat,
no completion**, which is exactly why it can afford to run every time. These hold, each asserted in
`tests/test_paper_lane.py`:

* **A claim cites its artefact or it is not a claim.** Every results row carries a `[Rn]` whose
  reference holds the artefact path and a content hash — believed through its bytes, the evidence
  gate's rule applied to prose. A row whose capture is unreadable survives disowned
  (`no artefact — reported in Threats`) and the threats section names the file: the paper reports
  verdicts and must not host a verdict without a witness.
* **Absence is `unknown`, said.** No contract → "the system model is unmeasured, not empty"; no
  evidence record → "verification is unmeasured"; an endpoint with no usage block → tokens
  `unknown` plus a threat. None of these render as a flattering zero — the confident-zero bug this
  repository has refused three times is refused a fourth time here.
* **Concepts are written down.** §2 is a definitions table (*Module contract, Four-gate review,
  Positive control, Pre-registered protocol, Repeatability, Machine-captured verdict, Experiment
  allocator, Attention report…* — the shipped `CONCEPTS` table), each entry cited to the code that
  enforces it, so a reader learns what `held` or `unevidenced` means before any number claims
  anything. §3 renders the contract as numbered definitions: the module set, the ownership map
  (one owner per state value), the input map (one handler per action), the dependency graph,
  forbidden boundaries, the reporting responsibility map, and the four gates' own verdicts —
  formal structure the gates already check, not a paragraph about it.
* **The document is generated, the fingerprint is the currency.** `docs/RESEARCH.md` equals
  `paper.render()` byte for byte (asserted), and `fingerprint()` excludes the clock: two assemblies
  of the same facts keep one document, one new capture moves it (the up-to-date check bites), and
  the JSON lands *before* the page so a page can never describe an assembly that failed to save —
  the ADR `save()` rule, one level up.
* **It may speak and record; nothing else.** `paper.py` imports stdlib only (line-by-line import
  scan — the `livelock.py` discipline: a module that cannot reach the toolkit cannot grow a gate
  later either), no gate, bar, ledger or chip imports it (source scan over
  `quality/acceptance/evidence/circuit/livelock/insights/lessons/roadmap/protocol/agenda/architecture/adr`),
  and `_paper_lane`'s body contains no `hard.append`, `out.status`, `out.error` or `allow_only`
  (asserted). It sits outside the commit veto beside the attention, abductive and architecture
  lanes, prints one feed line per *content* change (the summary carries the fingerprint, so an
  unchanged reassembly is silent rather than a second voice) and records one `run_metrics.jsonl`
  `ev=paper` line — `note` being the append no summary reads. `autopilot.paper_lane` is a real off:
  it hides the document, never the facts the ledgers already hold.
* **The document is about the game, in markup that renders.** Two things the operator called *odd* in
  `Workspace/snake_03122026/docs/RESEARCH.md`, neither of which any assertion about citations or
  fingerprints could catch. (a) The vocabulary table rendered a five-column row under a three-column
  header, because the `Causal claim` definition contains `held | refuted | unevidenced | inconclusive`
  and nothing escaped the pipes — the section a reader uses to learn what `held` means was itself
  unreadable. Every table now goes through `paper.cell()`/`paper.row()` (one renderer for one markup
  fact, rule 20 applied to markdown: separators come from the renderer, never from the data, and a cell
  collapses newlines too). (b) §1 printed `RQ(rule input_mapped(?)): does every captured play satisfy
  it, and does the instrument report its subject?` — **twice**, for two different rules, with a
  placeholder where the player's controls should have been: the paper asked every kind for a `subject`
  (`input_mapped` has never had one; `actions` is its field — rule 41's bug, one lane over) and asked
  about the loop's instrument rather than the player's experience. `_rule_rq()` now leads with the
  design's **own sentence** for the rule (`Snake body segments must never occupy the same grid cell.`),
  names the game's nouns through `invariants.reported_names()` / the kind's own args, and quotes
  `VOCAB`'s instrument sentence with its **fields substituted** — which required `invariants.VOCAB` to
  name `from_state`/`to_state`/`guard`/`forbidden`/`actions` in backticks, because substitution into
  bare prose would hit the words around them (`the reported **event** …` is not the `event` field). A
  rule with no sentence says who registered it (`registered by plan|harness|author`) instead of padding
  the line, and a milestone claim already ending in `.` no longer acquires a second `?`. Absence is
  still said, never symbolised: the results table writes *(observable the capture does not name)*, not
  `?` — a `?` in a results row is a value the reader has to go and decode. Held by
  `tests/test_paper_lane.py::MarkupTests` (the shipped vocabulary row asserts four unescaped pipes =
  three cells; a planted `a | b\nc` in a claims row must not grow a column or a line; the RQ lines are
  distinct per rule, name the mapped actions, the states and the guard, and contain no `(?)`; a 430-char
  architecture refusal must keep its head **and** its tail and name the dropped count and the file that
  holds the rest; §6.2 may not say "no rules were registered" two sections after §1 listed four; and a
  reporter that is not the owner of the value it reports is *said*, with the owner named — every one
  mutation-checked: unescape `cell()` or restore the old `subject`-only renderer and the run fails).
  Four naive `[:200]` cuts in the renderer were the same failure in the same document: `paper.clip()`
  keeps head **and** tail, counts lines *before* collapsing them (a number in the accounting must be
  measured, not estimated) and names the artefact holding the whole bytes; and
  `RQ(rule \`input_mapped\` · input_mapped)` printed one word twice whenever a harness-registered rule
  used its own kind as its id.

* **A paper over an unstarted project is fiction with a title page.** With no plan, no contract, no
  capture and no ledger line, `build()` returns `None` and writes nothing (rule 8, one level up).

### 40. The run may not lie about itself: instruments are the install's, a red pass is a capture, and an unborn project is not a broken one

Every one of these was read out of a run's own log (`Workspace/snake_03122026`, 2026-12-03) or
reproduced against the 4.7.2 arm64 binary, and each is asserted. They share one shape: the loop
reported a fact it had not measured, or measured the wrong thing confidently, and everything
downstream — sessions, boots, tokens, the operator's conclusions — paid for it.

* **A project's copy of an instrument is not editable by the loop, and drift is repaired, not
  trusted.** `tools/gb_harness.gd` in that project had been rewritten into `async func
  _run_screenshot()` — a keyword GDScript has never had — so `test`, `smoke` and `screenshot`
  failed *on the gauge* while the lane, the chips, the bar and the ledger all blamed the game
  (AGENTS rule 5's "verify tools are the honesty boundary" is worthless if the instrument inside the
  project can rot). `shipped_instruments()` reads the names from the install's own template
  directory (no second list to forget); `_ensure_script`/`_ensure_harness` compare the project's
  bytes against the shipped bytes and restore unmarked drift, reporting every restore and every kept
  patch through `data["instrument"]`, and `Agent._instrument_gate` refuses `fs_write`/`fs_edit` on
  them (`kind="instrument-read-only"`, in `circuit.REFUSAL_KINDS`, so a refusal is a decision and not
  a broken box). A person's edit is still possible — put `gamebuilder: patched instrument` in the
  file's header comment and it is kept and *named* on every pass. There is no tool that writes these
  files, and there must not be one: an agent that can edit the gauge can pass any test.
* **A red verification pass is still a machine-captured fact.** `Agent.note_verification` used to
  record only green passes, so a feature whose every verify call died red closed with
  `QA produced no machine-captured verdict` — the same words as "QA never measured anything" — while
  `docs/ERRORS.md` named the defect all night and nothing but the operator read it. Red passes are
  captured now, `last_verify_verdict` stays green-only so a red pass can never head a commit message,
  and the two cases say different things. `chips._chip_validate` keeps `? errors` honest off
  `data["errors"]`.
* **A capability must be probed and remembered, not paid for every feature.** Three screenshot boots,
  three GPU-seat holds, three `Couldn't create Vulkan device (VkResult error -3)` on this box under
  Xvfb — while `VK_DRIVER_FILES` pointed at the Mesa lavapipe ICD makes the *same command* write a
  real PNG (measured: `Vulkan 1.4.318 - Forward+ - … llvmpipe`). `_gl_fallback` tries the software
  ICDs once, `_gl_state` caches the answer in `.gamebuilder/caps/gl_context.json` keyed by the
  binary's identity plus the ICD catalogue (the `caps._version_of` rule, and a stamp naming a
  **deleted** ICD is discarded rather than replayed — that poisoned every later boot in the process
  until a test found it), and a box that cannot make a context declines with `kind="no-gl"` naming
  the remedy instead of paying for the dead boot. A software rasteriser is recorded in the perf
  profile's own note: frame numbers off llvmpipe are not a frame-rate measurement.
* **A feature the operator stopped still owes the ledger its costs.** `_feature_pipeline` built its
  `FeatureOutcome` *before* the try and then replaced it with `_run_feature_rounds`' return value, so
  an interrupt unwound the frame that had been filling it and the `finally` — written precisely so a
  failed feature reports its costs — billed `{"turns": 0, "tool_calls": 0, "tokens": 0}` for four
  sessions and ~430k tokens. The outcome is created once and **published** to the autopilot
  (`Autopilot.publish_outcome`) as soon as the feature starts; `Autopilot.report` is the report the
  cycle is building, so a `SystemExit` that unwinds `_run_cycle` cannot take it down with the frame;
  and `run.json` gained `attempted` beside `done`/`failed`, because three zeros stood for three
  different facts. `◆ feature {n}` counts from whether *this* outcome is already published — the
  `len(outcomes) + 1` idiom broke the day the list gained an entry before the feature finished.
* **The heartbeat is a pulse, not a transcript.** That run's log was 4761 lines and **4191 of them
  were `stats`** — 88% of the file saying *still here*, burying the two hundred tool calls that
  explain a feature. `feed._beat_stats` journals when something material moved (turns, tokens past a
  coarse step, the queue, a wait, the tool holding the box) and otherwise at a rate. The volatile
  line is still never recorded, exactly as rule 16 says.
* **A declared input action that nothing can press is not an action.** `input_actions: 8` was the
  audit's answer for a game with eight actions, every one carrying `"events": []` — they parse, they
  count, `is_action_just_pressed` is false forever — and the `restart` action the design, the
  architecture and the acceptance criteria all promised was not declared at all. The scanner now
  files `input-actions-unbound` per name (a warning while some actions are bound or the project has
  no scripts yet; an error when *nothing* is pressable and code is listening). `key_constant` knows
  the bare direction words, and `input_event_key_text(None)` **refuses**: writing
  `"physical_keycode":None` produced an action that looked bound forever. The harnesses press the
  project's own mapped actions, so an unmapped action means the invariant and causal lanes press
  nothing and the box reports a measurement it never made.
* **The bootstrap may not manufacture the defect its own auditor reports** (rule 8, one level down).
  `godot_cli_new_project` wrote `application/run/main_scene` pointing at a `scenes/main.tscn` it had
  not written, and `config/icon` at an `icon.svg` it had not written: `missing-main-scene` then sat
  on every audit of the run, unstaffed. The scaffold writes `run/main_scene` only when the scene
  exists, names what is still missing in `data["todo"]`, binds the actions it can name through the
  same `bind_input_text` lane `godot_cli_input_map` uses, and takes the design's own action names.
  And because Godot exits 1 on `no main scene defined`, `validate` reports that boot as **not run**
  (`data["boot_ok"] = None`, with the setting call in its sentence) — an unborn project is not a
  broken one, while a script that cannot parse is still red. That CLI line carried no `ERROR:`
  prefix, no file and no line, so every filter in `godot_log` passed it by and the pass came back
  `FAIL exit=1` with *nothing to read* — rule 5's "a failure with no text is not a failure", in a
  costume nobody had looked at.
* **A hint may only name a door that exists.** `docs_read(kind=state)` told every role that
  `docs_state(content=…)` writes STATE.md — a tool this registry has never shipped — and that the
  loop writes it at compaction; nine calls across two features went into a file that could not
  exist, because the **team** lane never called `ap._write_state` at all (only the single-role lane
  did). The hints are per-kind now and name `docs_append(kind="state", …)`/`docs_write_gdd`; the
  team lane writes the handover note in the pipeline's `finally`, beside the cost ledger and the
  livelock record. The factory test double had been *dropping* `write_state` on the floor — a
  swallow-and-pass double is how that bug hid, so `FakeJournal` mirrors both real write doors.
* **A prohibition the observable could never satisfy is `unevidenced`, not `pass`** (rule 30's
  positive control, in the rule lane): a `score` that only ever reported numbers against
  `forbidden: ["__never__"]` survives any number of trials with the two sides never comparable, and
  that `pass` buys a quality tick. Same argument for `validate`: an argument the instrument does not
  read (`monotonic` with `direction: decreasing`) is refused rather than silently dropped, while the
  flat strict-schema form is not executed for the fields it carries but never named.
* **An empty project is not measured.** QA is an engine boot and the reviewer is 20-30 calls on the
  same GB10; after an authoring session died on its clock having written **zero** files, both were
  convened to look at empty `scenes/`, `scripts/` and `tests/` directories. The livelock rule needs
  two identical attempts before it spares a lane, which is right for a reprint and wrong for the
  first attempt when the fact is already on the table. `changed is None` (calls never recorded) is
  unknown, and unknown never skips a measurement — a skip earned by absence is the fail-open this
  repository has already shipped once.
* **A repair is not handed a share of the clock and a red `✗`.** Instrument-queued work
  (`Feature.origin` outside `INTENT_ORIGINS` — a field, never prose) gets at least
  `autopilot.repair_minutes` for its authoring sessions; an ordinary feature keeps exactly the
  operator's `minutes_per_feature`, and QA/reviewer stay bounded by their own pass.
* **A pass that cannot run is refused before the seat is taken, and the project's scene is read in one
  place.** Three boots on the same first feature of `Workspace/snake_03122026`: `godot_cli_smoke`
  exited 1 with *`Can't run project: no main scene defined in the project`*, `godot_cli_screenshot`
  exited 2 with *`Cannot open file 'res://scenes/main.tscn'`*, and the lighting read-back answered
  *"no scene to look at"* — each holding the one GPU seat to hear the engine say what an offline read of
  `project.godot` already knew, and each filed as a red **game** verdict when the missing thing was a
  file the loop had never written. `GodotCLI._preflight_scene()` answers first (free: the scanner plus
  one `stat()`), the hint names `godot_cli_scene` / `godot_cli_project_setting`, and the kinds
  (`no-main-scene`, `scene-missing`) joined `circuit.REFUSAL_KINDS`, because the harness saying "there
  is nothing to run" is a decision with a named fix, not a broken box. Four properties, all asserted in
  `tests/test_godot_project.py::ScenePreflightTests` with `_run` stubbed to **record entry**:
  six scene-dependent passes (`smoke`, `screenshot`, `environment`, `playtest`, `spec_check`,
  `perturb_check`) refuse with *zero boots recorded* — a refusal that costs a boot is the bug, not the
  fix; a traversal path is refused as `sandbox` **before** any `is_file()` of it, because a
  file-does-not-exist message about `/etc/passwd` is an existence oracle over the host; a project whose
  scene really is on disk still reaches the engine (the mutation direction — a pre-flight that fires on
  a healthy project is just a new way to stop shipping); and a scan that cannot read the project is
  **unknown**, which never refuses (rule 22's absence rule aimed at the box's own instrument). Four
  passes had also been answering "which scene does this project run" with four copies of one regex over
  `project.godot`, which cannot tell `run/main_scene` from another section's `main_scene`, nor a value
  from a comment — one `_resolved_scene()` now, guarded by a source scan.

* **A recursive search outside the project is a stall, not a tool call.** One session spent **123 s**
  on `grep -rl "GBSpec" /home/donutloop …` and died mid-search. `shell.sweep_outside_jail` refuses
  it and names the doors that stay inside the jail (`fs_grep`, `fs_find`, `godot_cli_api`). Ordinary
  commands are not accused — a guard that fires on `python3 /usr/bin/foo.py` is a reason to find
  another way, and both directions are asserted.
* **The reviewer's evidence budget is not for the harness's scratch.** `tools/gb_eval_gen.gd`,
  `gb_api_out.json`/`gb_api_req.json` and `.import` sidecars are filtered from the unborn-HEAD diff by
  `instrument_file_names()` — the same parity rule as rule 19's `SCRATCH_FILES` and rule 27's
  `keep_names`. A reviewer that spends its budget on the instrument is a reviewer that refuses the
  feature for having changed nothing (rule 19's 26-hour bug, one file over).

**The test-hygiene lesson from the same week, kept because it cost a whole afternoon of
confusion:** `mock.patch` is a stack. A class that started two patches over the *same* attribute
(`godot_cli.execute`, for the dead-device probe and then the ICD retry) and stopped them in
start-order left the *second* fake installed for the rest of the process — every later test in the
module "ran Godot" against a Python function and died with a Vulkan error nothing had caused.
`tearDown` unwinds `reversed(self._patches)` now. When a module passes test-by-test and fails as a
whole, suspect state that outlives the test before suspecting the product.

### 41. The dialect is not the claim: a contract repairs what GDScript spells, and a stop is not a defect

The same operator, the same box, one hour later (`Workspace/snake_03122026`, 2026-12-03, 21:27:28 →
21:37:05). The design phase wrote a real plan — 4 systems, 4 actions, 3 invariants, 3 scenes, 3 causal
claims — and the run produced **no architecture at all**, then built on top of nothing, then reported
the operator's own Ctrl-C as a defect. Three completions, 14 134 tokens, 236.78 s, and every one of
the failures below is the loop refusing to believe a fact because of how it was spelled. All asserted
in `tests/test_architecture_lane.py` (`ModelDialectTests`, `FallbackAlwaysExistsTests`),
`tests/test_autopilot.py`, `tests/test_factory.py`, `tests/test_livelock_lane.py`,
`tests/test_runlog.py`, `tests/test_feed_planes.py`, `tests/test_cli_lane.py`. Six of them were
mutation-checked by neutering the fix and watching the run fail: `_repair_member`, the observable
vocabulary in `reports`, a `reported_names` that reads only `subject`, the fallback's reporter
staffing, the seam-stop exemption, and the `SystemExit` half of the hard-stop handler.

* **A naming fact is repaired with a receipt; an uncheckable claim is refused.** The model wrote
  GDScript and the validator read it as vandalism: `'get_state() -> StringName'`,
  `'func get_next_position(current_pos: Vector2i, action: StringName) -> Vector2i'`, `'start_game()'`,
  `reports: 'snakehead.position'` — four `arch-invalid` refusals that killed all three drafts *and*
  the enforceable fallback, because the fallback copies the design's own rule subjects into `reports`.
  Stripping `func`, a parameter list and a return type is notation, not a claim, so
  `architecture._repair_member` repairs **every** bad entry in the blamed list at once (`_blamed` finds
  a list item by its quoted value, not just by index) and each repair lands in `problems` and
  `docs/ARCHITECTURE.md`. What it will not do is invent: `_member_name` returns `(None, None)` for
  `Score!`/`GetState`, and the draft dies naming the field — and a repair that lowercases a name the
  author chose is forbidden, because the four gates then read a document that disagrees with the file.
* **One fact, one vocabulary across three lanes.** `contracts[].reports` takes an *observable*, in the
  shape `core/counterfactual.py`'s matcher already accepts (`score`, `SnakeHead.position`,
  `Arena/Snake/score`, `snakehead/position`) — `invariants.validate` accepted all four from the same
  model answer one turn earlier, so the architecture was refusing what the rule lane believed.
  Comparison goes through `observable_key()` (case and separator are spelling), and the other half is
  asserted: prose (`"the score over time"`) is refused, and a canonical form that matched everything
  would be a gate that cannot fail.
* **A rule owes the report its own kind names.** Coverage used to ask every invariant for a `subject`,
  so `event_after_input` — whose required field is `event` — produced `rule-subjectless`, a defect the
  author could not lift because the rule lane never reads a `subject` for that kind. `invariants.REPORTED`
  is the one table of what each kind reports (`monotonic`→`subject`, `event_after_input`→`event`,
  `conservation`→`lhs`+`rhs`, and the offline kinds → nothing), read by coverage **and** by the
  fallback's reporter staffing, both directions asserted.
* **A precondition must be satisfiable by construction** (rule 37's rule, applied to the thing that
  made it concrete). `Agent._arch_gate` refuses code writes without a contract, so `_fallback_document`
  is the only thing keeping that a gate instead of a wall — and it died on the live plan. It now
  survives a system called `3D Renderer` (`_slug_name` produces an identifier; the validator may drop
  an item it cannot *name* a file for, nothing else), staffs a reporter for every observable and event
  the design's rules name, and rewrites the happy-case `then` to say which fact the module reports.
  The live plan is the fixture: fallback → four gates → `ready`.
* **Absence is said once, with an address.** `refine` logged its no-document reason at WARNING while
  the feed owns the WARNING stream — the live terminal showed `!` and `arch` lines plus a run-log
  record for one fact — and `autodiscovery`'s `_arch_reason` pointed the operator at
  `.gamebuilder/architecture.json` **on a run that had never written one**. Now: the reason is the
  refusal text when there is one, `NEEDS_OPERATOR.md` when the drafts are gone, and the fallback's own
  admission (`NOBODY — this is the enforceable FALLBACK design`, rule 35's precedent) when the loop
  shipped the default. `refine`'s no-document path also *states* a problem now
  (`nothing to build against: …`) where the code used to carry an `or "no reason reported"` branch.
* **`NEEDS_OPERATOR.md` is one bullet per refusal.** Four identical bullets for one architecture —
  the note's whole job is answering "what is it stuck on?" without a transcript, and four clones of a
  sentence read as four problems. `note_operator` keys on **(lane, reason)** and keeps every target
  (bounded, newest last); `escalation()` prints one line naming them with a `(+N more)` count and a
  `said N×` CrashLoop receipt, and `status()` carries the queue on the machine plane so a reader that
  is not a human at 04:00 sees the same fact.
* **A person's stop is not a defect, and the ladder must not be asked.** One Ctrl-C, and the feature
  was booked `unverified — QA produced no machine-captured verdict` — a sentence that is both untrue
  (the reviewer had approved, the *measurement* was never convened) and **the exact string**
  `stuck.REPAIRS` matches, so the loop queued `fix-no-captured-verdict-blocking-i` at priority 0 and
  prepared to pay another team for a keypress. The factory now remembers *which seam* the stop landed
  at (`_stopped_at_seam`), the commit gate issues `INTERRUPTED` naming the operator and the role that
  was never convened, `Roadmap.mark_planned` keeps the attempts unspent (an attempt ceiling is a box
  budget, and Ctrl-C must not be able to spend it), and `_run_cycle` neither books a failure nor
  consults the escalation ladder. Asserted both ways: a not-stopping autopilot with a capture-less QA
  is still refused with the machine-captured-verdict sentence.
* **A feature the loop refused is better than a feature it cannot staff.** The model's plan contained
  `Install Godot templates · verify: godot_cli_validate`; the loop convened a team, burned an attempt,
  and staffed a repair of the failure. Toolchain work is the installer's (`toolchain.INSTALL_DOOR`,
  which checks SHA256, magic bytes and the ELF `e_machine` before executing anything), and an item
  whose `verify` names no shipped instrument is a wish — `planner.refuse_unverifiable` drops both,
  **says** each drop on the feed and the log, and its instrument vocabulary is imported from the
  architecture lane's `VERIFY_COMMANDS` with a parity test against the real registry, so the loop can
  never queue a gate with no door (rule 19's wall, in the planner's own voice).
* **The record of a hard stop has to say whose stop it was.** The handler caught `KeyboardInterrupt`,
  but in raw mode the product translates 0x03 itself, so what arrived was `SystemExit(130)`; it sailed
  past, the `finally` ran with `rep` unassigned, and `run.json` closed `done 0 · failed 0 · attempted
  0 · "the run ended"` on a run that had attempted a feature. Both are caught now, the code is never 0
  for a stop, and `attempted` comes from the outcome `publish_outcome` already placed in the report.
  `AutopilotReport.failed` stopped counting `skipped` and `interrupted` as failures — a decline and a
  person's gesture are not the box losing — with `interrupted`/`skipped` counted separately.
* **A machine-captured refusal is a decision, and the log has to file it that way.** The two guard
  refusals in that log (`kind=guard-blocked` for a whole-filesystem `find`, for `rm -rf ~`) were
  journalled at **ERROR**, because `runlog.REFUSAL_KINDS` listed `"guard"` while `core/circuit.py` —
  the authority — says `"guard-blocked"`; every refusal kind added since (`arch-missing`,
  `adr-missing`, `read-first`, `instrument-read-only`, `test-budget`, `bad-arguments`) would have
  joined the pile, and `feed.warning(...)` rows (`the architecture lane produced nothing`) were stored
  at `info`, below the filter a reader would use. `runlog` now *imports* `circuit.REFUSAL_KINDS` (the
  parity is the test) and files refusals and warnings at `warning`; a red pass is still `error`.
* **A measured fact has to be allowed to travel to the screen.** Eleven shell commands, every one
  rendered `exit=?` — green and red alike — because the chip regexed `exit=` from the content while the
  shell lane writes `(exit 0, 0.0s)`, and `exit` was not in `CHIP_KEYS`, so the tool's own measurement
  never reached the event plane either. Now `data["exit"]` is the source, `timed_out` renders
  `exit=timeout`, and `?` is reserved for what it now means: nobody measured it.

**The lesson this lane keeps from its own testing:** two of the fixes in this batch were *remembered*
as landed when they were not — a drafts loop that never existed, a `note_operator` signature that was
never its shape. The rule that caught them is the one AGENTS has always stated for the product and
never for the agent's own account of it: **read the file before describing it**. Every claim in this
rule was checked against the source or the artefact it names; every claim that was not is the reason
rule 1 exists.

**The same class, one hour later, in the half that was still unfinished** (the same run, 06:14).
Three more ways for a validator to accuse the loop of writing GDScript correctly:

* **Members are spelled with their underscore.** `_process`, `_draw`, `_score` were `arch-invalid`,
  because `api`/`signals`/`owns_state` were checked with the *declaration* regex, which forbids a
  leading underscore — the model was refused for naming a virtual method the engine calls. `MEMBER_RE`
  is the member spelling (an identifier or `_` + an identifier); `IDENT_RE` stays where a declaration
  is being checked. What `_member_name` still refuses is invention (`Score!`, `GetState`) and what no
  repair may do is **lowercase a name the author chose** — the four gates would then be reading a
  document that disagrees with the file on disk.
* **A `reports` entry written in the rule lane's own notation is notation too.** The brief taught
  `reports` to carry "the subjects of the design's rules", and the model wrote `monotonic(snake_length)`
  — the exact shape `invariants` prints — and was refused for it. `_repair_reported` extracts the
  observable (`snake_length`) using `invariants.REPORTED`, keeps a receipt, and the brief now shows the
  accepted shape *and* the forbidden one; what stays refused is prose (`the score over time`), which no
  instrument can fail. A validator that refuses the notation its own brief taught is not a gate.
* **A claim the document already makes elsewhere is carried, not re-demanded.** `input_map` and
  `state_owners` naming an owner that the module's own `handles`/`owns_state` had not echoed used to
  come back as a defect for the author to retype; `_carry_claim` copies the already-declared owner
  across, with a receipt in `problems` and a line in `docs/ARCHITECTURE.md`. Two fields holding two
  answers about one fact is the defect; copying is the fix, and refusing until a human retypes it is
  the loop making work out of its own bookkeeping.
* **`validate` stops at the first offence — right for a verdict, wrong for a brief.** The live session
  had three defect classes and `arch_review_rounds: 3`; each draft was shown **one** defect, fixed it,
  and died on the next, so the best draft was the one that had got furthest and the run shipped the
  fallback anyway. `_further_defects` neutralises each blamed value in a copy of the raw answer and
  re-validates, to enumerate what else is wrong (bounded), and **stops where a repair would dig a
  hole**: neutralising a refused `path` deletes the module, and the defects that then appear
  ("nobody owns this state") are the harness's, not the author's. Held by
  `tests/test_architecture_lane.py`'s `ModelDialectRoundTwoTests` and `DraftFeedbackTests`, including
  the direction that matters — a healthy document must not acquire a defect from the sweep.

### 42. The recorder is installed with the project, and "report it from the game loop" is one spelling

The same run (`snake_03122026`, 2026-12-04, 06:23:12 → 06:39:08) spent **700.0311024188995 s, 16 turns,
27 calls — 26 reads, 1 write** and never shipped `initialize-godot-project-and-scene`. Read alone, the
session looks like a model that likes reading. Read with the artefacts, it walked into a wall the harness
built: the design's rules, the module contract and the model card all ordered it to *report the facts the
rules need*, and

* the recorder was **not in the project** — `fs_find **/gb_spec*.gd` → "nothing matching", and
  `godot_cli_api` answered *"GBSpec: NOT in this build — ask near names from ClassDB"*; the scaffold only
  ever installed `tools/gb_harness.gd` + `tools/gb_assert.gd`, while `godot_cli_spec`/`godot_cli_perturb`
  silently shipped `gb_spec.gd` into `tools/` as a side effect of a pass whose *own* verdicts then came
  back `unevidenced`. Rule 40's own argument, applied to the file it never covered: a project's copy of an
  instrument must come from the install, and the loop may not be told to call a gauge it has no door to;
* the name was **unreachable from the scripts it had to write**. `templates/godot/gb_spec.gd` is
  `extends Node` with no `class_name`, so the only way the name resolves is the **autoload** — which the
  scaffold never registered — and GDScript resolves an autoload identifier only when the engine boots the
  game. The real 4.7.2 arm64 binary, measured: a game script with bare `GBSpec.report("score", 0)` is
  **red** (`Compile Error: Identifier not found: GBSpec`) under `--check-only --script` and under
  `--script`, and **green** when the same script is loaded by a booting game. The lane's own fixtures
  (`tests/test_spec_engine.py`'s `MAIN_BUGGY`) had it right all along — `_spec = get_node_or_null
  ("/root/GBSpec")` + `_spec.call("report", …)` — while every hint, the contract's happy-case `then`, the
  VOCAB instrument sentences and the model card taught the shorthand. An author who obeyed the docs was
  punished by the gauge that reads them: a correct file goes red, an unmeasured rule stays `unevidenced`,
  `rules-measured` breaches, and the loop cannot tell the difference between "wrong" and "not compiled".

Four things are now true, each asserted:

* **`scaffold_project()` hands over the gauge** (`godot_cli._ensure_spec_recorder`, the same door the
  spec/perturb passes use): `tools/gb_spec.gd` is installed from the shipped template, drift is restored
  unless a person's `gamebuilder: patched instrument` header says otherwise (rule 40's rule, reused), and
  `[autoload] GBSpec="*res://tools/gb_spec.gd"` is registered — an existing `GBSpec` entry is **never**
  replaced, because installing a missing gauge is allowed and swapping somebody's recorder is not. One
  autoload entry, however often the bootstrap runs; the registration is *said* through `_note_instrument`
  (a silent install is the drift this repository refuses). Held by `tests/test_godot_project.py
  ::ScaffoldHonestyTests` (install, idempotence, a project's own recorder left alone).
* **One spelling, in one place.** `counterfactual.RECORDER_SNIPPET` / `RECORDER_WRONG` / `RECORDER_IDIOM`
  are the shipped teaching, and `report_hint(name)` is the one renderer of "how do I report this fact" —
  `invariants.py`'s VOCAB and unevidenced hints, `counterfactual.py`'s four verdict hints, `model.py`'s
  unreported-fact sentence, `architecture.py`'s `rule-unreported` defect and its case `then`, and
  `godot_cli`'s verdict summaries all call it. The hints now say what is wrong about the shorthand rather
  than merely being right: *fetch it in `_ready()`* (the field-initialiser form is `get_node: Not a child
  node`, which the template's own comment had always said and nobody had read).
* **The failure names both doors.** `_recorder_notes(v)` reads the verdict (not the author's text, which
  could be fiction) for the two spellings this build really prints, and says: run `godot_cli_new_project`
  (you may not write the file — rule 40's instrument gate refuses it), and reach the recorder through the
  node. Attached by `lint`, `run_tests`, `spec_check` and `check_script` — the passes that can see the
  error. An unrelated `Identifier not found: GBFeel` must not attract the lecture (`MutationPairTests`, in
  the offline half).
* **The engine decides whether the teaching is right.** `tests/test_spec_engine.py::RecorderIdiomTests`
  generates the script **from `RECORDER_SNIPPET`** and asks the real binary: the shipped idiom compiles
  under `--check-only`, and the shipped `RECORDER_WRONG` does not — with `godot_cli_new_project` and
  `get_node_or_null("/root/GBSpec")` named in the failure. So the advice cannot rot back into a rumour:
  if Godot ever *accepts* the shorthand, that test says so instead of the hints quietly keeping a line
  that only fails in production.

**The test-hygiene note this one cost:** `check_script` takes a path the **jail** resolves, so a
project-relative path silently resolves to `workspace/scripts/…`, returns `not-found` in `error=`, and
leaves `ToolResult.content` **empty** — an assertion about the engine's output then reads as "the engine
said nothing about GBSpec". A missing file whose message lives in `error` and not `content` is exactly
the bug AGENTS rule 3 names; the test passing an absolute path is the workaround, the fix is that
`ToolResult.failure` already reads either — do not assert on `content` alone in a new CLI test.

### 43. A required artefact whose answer is already on disk has to offer the bridge, not the form

The same feature, four minutes later (06:39:08 → 06:42:31): the gate refused `fs_write
(snakelogic.gd)` — `no accepted architecture decision covers scripts/snakelogic.gd` — the author tried
`adr_write` **three times** and got `adr-invalid.decision` each time, `arch_status` returned `no module
contract`, and the session died at **26 reads to 1 write** with the file it was written still unwritten.
Everything in that sentence is true and nothing in it is a mystery: the project's own
`.gamebuilder/architecture.json` already said who owns the score, what api `SnakeLogic` exposes, which
facts it reports and which command verifies it. Rule 36's "a gate with no door is a wall" was satisfied
in the letter (`adr_write` is in the engineer's toolkit) and violated in fact: the door existed and the
answers were somewhere else, and the loop had no bridge between them.

* **The contract is the answer, so the lane quotes it.** `adr.draft_for(arch, paths, feature=…)` renders
  `title`/`context`/`decision`/`consequences` from the `Contract` that owns the file — its `purpose`,
  `owns_state`, `api`, `signals`, `reports`, `handles`, `writes`, `verify` — and nothing else.
  Ownership is resolved through **`Architecture.contract()`**, the matcher the four gates already use:
  a second "who owns this file" in this lane would disagree with them about which files the author
  wrote (rule 19's two-answers bug, in the lane whose job is to quote the document). The rendered
  `consequences` names the module's `verify` command, and where the contract promises no reports it says
  so in those terms (an unreported fact is `unevidenced`), because an ADR with no instrument behind it is
  the paragraph `architecture.enforceability` already refuses.
* **The author wins where it spoke; the lane fills only blanks.**
  `adr_write(affects=[…], draft_from_contract=true)` fills just the sections the caller left empty and
  returns which ones it wrote (`data["drafted"]`) — said in the content,
  *“read it; a decision nobody read is a caption”*. The drafting receipts go in `evidence` (the field
  `render()` prints as “Evidence cited”), never in a new field and never in `source`: `validate()` admits
  `agent|model|operator`, and a fourth value invented here would have the record refused for saying too
  much.
* **Absence is a named absence; padding is refused.** No contract, or no contract module claiming the
  file ⇒ `adr-no-draft` with the two refusals kept apart (`there is no .gamebuilder/architecture.json`
  versus what `adr_status(action="draft")` says about this path). A six-section record padded out with
  the author's name and a shrug is the form this lane exists to prevent.
* **`adr_status(action="draft", paths=[…])` is READ tier.** QA and the reviewer cannot author a decision
  (rule 36) and can still see what the engineer is being asked to sign — a required artefact only one role
  can read is a receipt, not a shared document.
* **A hint may only offer a door that opens.** `require()` computes
  `seeded=bool(draft_for(arch, [want]))`, so the seeded wording appears only when that call would
  actually render: no contract, or a file the contract does not name, gets the six-sections hint instead.
  Three call sites used to hand-write this hint and each taught a different call; they now all call
  `adr.write_hint()` (one fact, one voice, one label — rule 20).
* **`_contract_for_gate()` is the only thing the agent reads of the contract**, and it reads it to phrase
  a refusal, never to decide one — `quality.py` still never opens `.gamebuilder/adr/` and the gates stay
  fields. Held by `tests/test_adr_lane.py::ContractDraftTests` (draft → `validate()` green both ways, the
  verify command quoted, absence not padded, blanks-only filling, the gate refusing and then accepting the
  same `fs_write` through the real `Agent.execute_tool`, and the read-only draft door).

**The vocabulary lesson for every future gate in this repo:** when a refusal names fields, the message is
not finished until it names where the values come from. `adr-invalid.decision` told the model what a
decision is *not*; nothing told it that the answer was 400 bytes away in a file the same session had
already been pointed at by another refusal. A hint is an instruction — the model reads it as one.

### 44. The debug lane: the loop knows more than the screen shows, and the log says how much it hid

Rule 20 made excerpts honest. What it did not make reachable was the other half of the problem: the
`log.debug("why we dropped it")` calls this package has contained since the beginning were invisible
twice over — first with no handler installed anywhere, then behind the run log's `info` floor — so a
debugging reader had no reason to suspect that a whole class of explanation existed, and went to
reconstruct the run out of `.gamebuilder/*.json` by hand. That reconstruction (`snake_03122026`,
2026-12-04) is what produced rules 40–43; this rule is the same questions answerable from one file.
Six things are now true, each asserted where it lives:

* **The level is a door, and there is one switch for it.** `runlog.LEVELS` has `debug`; `--log-level
  debug` (or `GB_LOG_LEVEL=debug`) opens it, and `GB_DEBUG`/`GB_DIAG` additionally un-clip every
  excerpt through `diag.verbose()`. `diag.install_log_bridge` is the only thing that turns a
  `log.debug(...)` into a record — an unbridged debug call is a comment, and a bridge whose *logger*
  level drops records before the handlers collects nothing while reporting success.
* **The screen never sees them.** `feed.attach()` listens at WARNING and the bridge is what carries
  DEBUG, so a debug line can never become the second voice rule 20 forbids. The bridge is installed
  per run log, not per process, or a resumed run would keep writing the first session's file.
* **The statements sit where the artefacts were not enough.** The three doors of
  `GameFactory._prepare_contract` (the stored document with its fingerprint/source/module count, the
  drafter's answer *including what it refused with*, or the enforceable fallback with its receipt
  count) — three outcomes that all end as the same `architecture.json` and all fail identically on the
  terminal; and `architecture.refine`'s per-attempt outcome: `architecture draft N refused: <every
  validator's whole sentence>` and `… reviewed NOT ready (2/4 gates pass): <the gates' own defects>`.
  The terminal keeps the cut form; the log keeps the bytes, so "which gate, and on what field?" has an
  answer without re-running the feature. `tests/test_architecture_lane.py` reads the bridged JSONL back
  and asserts the text, the round number and the gate count. And the clock each role session is given is
  said as it is computed — `budget for engineer on <feature>: 35.0 min split over 3 session(s) = 700s
  each` — because a session that dies at a *round* second died at a budget, and rule 15's denominator
  (the number behind eighteen engineer sessions dying at exactly 420 s with their implementation still
  streaming) had never been written down anywhere.
* **A filtered level is counted, not merely obeyed, and the file is named.** One closing row carries
  the log's path, how many records it holds and what the floor hid — `log
  .gamebuilder/runlog/<session>.jsonl · 94 record(s) · 412 line(s) sat below the info floor and were
  not written; the first was `agenda gains` — --log-level debug keeps …` — and when the log never
  opened it says `log off — PermissionError: denied` with the writer's own reason and **no counts**, because
  a `0 records` line about a log that was off is the flattering zero again. Debugging a run starts with
  opening its file, and until this row the closing block never said where it was. An uncounted filter is
  this repository's confident zero too — `counts()` alone cannot tell "the loop had nothing to say at
  debug" from "you filtered it out" — and the flag the line names is checked against the real parser,
  because a hint that sends a reader to a flag which exits 2 is rule 43's broken door.
* **A claim and a measurement may not share a name.** The journal's pre-call row now says
  `expect_device_pass` (a guess from the tool's name, which is the only thing that exists before the
  handler runs) and the completion row carries `box_pass`, sampled from the one seat counter around
  the call — `False` included, because absence must not be renderable as either answer. They used to
  be one field, `heavy`, derived from `HEAVY_PREFIXES`, and the live journal reads `godot_cli_status …
  heavy=true` for a tool that reads files. The root was one level down: **`ToolResult.metrics` did not
  exist**, so rule 15's seat-sampled billing — `getattr(res, "metrics", {})` — answered `{}` for every
  call that ever ran and fell through to the `startswith("godot_cli_")` table it was written to
  replace. The ledger's boot column was fiction in both directions inside a single line, and a defaulted
  `getattr` on an undeclared field is why nobody noticed. Held by `tests/test_core.py::BoxPassAccounting-
  Tests` (the answer rides on the result both ways), `tests/test_activity_lane.py` (claim vs measurement
  vs absence) and `tests/test_diag_lane.py` (the journal records the seat's answer, not the filename's).
* **A display budget and a diagnostic budget are one number, and the accounting is not the flexible
  part.** `feed._TOOL_LINE` is handed to `diag.summarize` *and* to `truncate_to`; the old fixed 110
  display cut ran after a 110-character summarize that had reserved 24 characters for an accounting
  sentence 30 long, so the first thing cut was `[+203 chars, 4 lines dropped` — the fragment that
  denied being a fragment, with the failing assertion losing the remaining columns. `util/term.
  truncate_to` now keeps a trailing drop accounting and shortens the body instead.

**And the closing block names the clock it is printing.** `report.summary_lines` takes the operator's
wall (`RunLog.elapsed()`, the same number the journal's `run_closed` row carries) alongside the feature
loop's `AutopilotReport.wall_s`, prints the larger, and names the smaller in parentheses when they
differ by ≥5 s; the turn and call totals are labelled `across the features`, because the team-cost row
beside them bills the *team*, design and architecture included. The live run printed `in 51s` above a
`wall_s=300.7` journal row and a cycle row accounting for 283 s — two answers to "how long was my
run?", neither wrong, both misleading. The same block now marks an interrupted feature `■` — the glyph
the feed already uses for `not convening qa: the operator asked the run to stop` — instead of the `✗`
that rule 41 spends a whole paragraph on, and `skipped` gets `·`: one mark per kind of ending, so the
timeline cannot accuse a person of the box's failures. Held by `tests/test_autopilot.py` (both),
`tests/test_runlog.py::DebugFloorTests` and `tests/test_factory.py::ContractDoorLoggingTests`.

### 45. The self-heal lane: the loop owns every block, and the screen is the only voice

The 2026-12-04 `snake_03122026` run (`make a 3D neon snake: 60fps, grid-locked AI food spawning,
game-over screen`, session `20261204-cb19ac`) shipped nothing and left a screen full of sentences that
each described the loop waiting for somebody. None of them was a fact about the game. Nine things are
now true, each asserted where it lives; the governing rule is AGENTS rule 18 (*the loop does not stop
itself; a human stops it*) read to its conclusion — **a block is work, and work is staffed**.

* **There is no operator inbox.** `core/livelock.py` no longer writes `NEEDS_OPERATOR.md`, exports no
  `write_escalation`/`note_operator`/`clear_operator_notes`/`escalation`, and its `status()` carries
  `unresolved` — machine data with `lane`/`kind`/`target`/`why`/`since_inputs`. An old ledger with an
  `escalations` key still loads (the key is dropped on save, nothing is destroyed): `.gamebuilder/**`
  is never deletion material. `tests/test_livelock_lane.py` asserts the absence structurally, so the
  file cannot come back as a side effect of a refactor.
* **A block buys a move, then the loop continues.** `GameFactory._resolve_block` classifies a
  `wait_for` cycle (`harness` / `role` / `unknown`), staffs p0 work naming the file, the fix and the
  verify command, records the block with its receipts, and *keeps building*. `stall_after_attempts`
  stops paying for a lane that has already measured the same bytes; it does not bench the feature,
  and the next feature boundary re-arms it.
* **A measurement that cannot be taken is staffed as instrumentation.** When a falsified rule or claim
  has spent its repair budget, `_staff_measurement_fix` queues a priority-0 feature whose deliverable
  is the missing report (`report it from the game loop with the `GBSpec` recorder — the node under
  `/root`, fetched in `_ready()``). Nobody is asked to notice.
* **The contract may not be a wall, and GDScript is not vandalism.** `architecture` repairs what its
  own vocabulary makes unambiguous and refuses what it cannot verify (rule 41's line, held at the new
  edges): an instrument autoload (`GBSpec` → a path that is not the shipped recorder) is carried onto
  `tools/gb_spec.gd` with a receipt, and an instrument autoload needs no project contract;
  `_carry_systems()` assigns a design system that no module names — a module that owns its name, or
  one whose `systems` claim matches, or a **generated** `<slug>.gd` contract, receipted — so
  `system-unowned` is now only ever said about a system too garbled to *name*. `minimal_document()`
  is the same argument for `Agent._arch_gate`: an unreadable plan may not make writing code impossible,
  and the document says `source: "minimal"` rather than pretending somebody designed it.
* **A hand-written engine command is carried onto the audited door.** `planner.refuse_unverifiable`
  used to compare the *first word* of `verify` against `"godot "` — which can never match once the
  string has been split — so the planner's own `Initialize Godot Project · verify: godot --path . --quit`
  was refused as a wish and nobody was assigned to scaffold the project. The check now matches the
  whole command (the architecture lane's `_oracle_ok` rule, one definition) and `_shipped_door()`
  carries it onto `godot_cli_validate`/`_test`/`_smoke`/`_import`/`_profile`, saying so: the note is
  prefixed `planner.CARRIED`, `planner.is_carried()` distinguishes it, and the feed prints `↻ planner
  carried:` for a repair and `⛌ planner refused:` for a rejection. A genuine wish is still refused,
  and `test_a_wish_is_still_a_refusal_and_never_a_receipt` is the mutation pair.
* **A session that never reached the endpoint is unbilled, not free.** `RoleRun.tokens` defaults to
  `None`, so QA's killed session reads `tokens unknown — the endpoint reported no usage` in the ledger
  and the closing block instead of `0 tok` (rule 15's confident zero, one field over).
* **An unwound run still knows how long it ran.** `rep.wall_s` is published with each outcome, not
  only when `_run_cycle` returns: a hard stop used to print `in 15m34s (0s of it in the feature loop…)`
  above a feature row that said `712s`.
* **A warm stream that answers nothing is a transport fault.** `LLMConfig.idle_event_timeout_s` bounds
  the silence between *useful* SSE events (content, reasoning, tool arguments — keep-alive comments do
  not count), and a breach is `kind=stalled, retryable=True`, which the existing ladder re-asks. The
  socket timeout could not see this shape: bytes keep arriving, and two sessions on that run sat 742 s
  and 900 s in it while the terminal said only `… waiting for first token`. `0` turns the ceiling off
  and leaves the socket timeout as the only governor; `first_token_timeout_s` is the pre-token bound.
* **The screen has one voice, and the hidden lines are named.** `diag.ui_listening()` is a counted
  reference held by `feed.attach`/`detach`, and the fallback stderr handler carries
  `diag.ui_voice_filter`, so a `log.warning` cannot print the same sentence the feed already printed
  (the client learned this lesson first; the module-wide handler had not). Attach is counted, not
  booleaned, and the **sign** is the instruction — `ui_listening(-1)` used to *increment*, and a caller
  releasing in a `while ui_listening()` loop spun the counter up and hung the run. The bridge writes
  `event="log.<module>"` with the record's words in `text`, and `RunLog` remembers the first row the
  floor hid (`suppressed_first` + `suppressed_head`), so the closing block says which line you missed
  rather than quoting the verb that wrote it.
* **The operator's console is a reader, not a second control plane.** `gamebuilder/console.py` answers
  `/status` — what the loop claims to be doing (`core/activity.py`'s beat, checked against `/proc` and
  its own age: a dead beat reads as *went quiet*, never as *working*), its role/phase/tool, the session
  clock in the seconds the loop computed it from, the box (`host.dgx.HostProbe` + `safety.gpu.GATE`'s
  holder and in-flight completions), the team's bill (unknown tokens stay unknown), the queue and what
  is next, the loop's own unresolved blocks, and the last refusals from the run log. It is injected
  into the input lane as a zero-arg `status=` callable, so `input_lane.py` still imports no toolkit and
  names no scope, and `NeverGates`-style **ast** scans (not substring scans — the docstring names the
  things it promises not to touch) hold both modules to that. A console that raises is said with its
  exception and degrades to the queue; a display line may not cost a run.
* **The brief teaches the doors that exist.** The engineer's brief now names `godot_cli_api` as the
  answer for an engine signature (`Tier.READ`, granted to engineer + QA in rule 38) — an unmentioned
  door is a door nobody walks through, and the coder was guessing arities and enum indices.

**What is deliberately not claimed:** the loop still *reports* refusals — that is instrumentation, not
a human queue. `tests/lanes.json` was re-measured (`make calibrate`), not edited, and
`tests.test_console_lane` is in the table by measurement (`light`, no seat, no boot, no completion).

### 46. The reporting batch: the 2026-12-04 run's own artefacts, read line by line

The same session (`Workspace/snake_03122026`, `20261204-047a4c`, 15m16s, one feature, one engineer
killed at 700.03 s, zero commits) left `run.json`, `run_metrics.jsonl`, `livelock.json` and a 124 KB run
log on disk. Every item below is quoted from those bytes — not from the terminal, which is where the
first nine looked fine — and each is asserted where it lives. They share one shape: **a field was
written on the path that returned, and the path that was interrupted or emptied read as a fact of a
different kind.** Rule 40 published the *outcome* for exactly this reason; these are the fields one
frame further out.

* **The loop's own clock has to be published from the frames a hard stop unwinds.** The closing block
  printed `0 feature(s) shipped … in 15m16s (0s of it in the feature loop; the design, the contract and
  the boot took the rest)` above a feature row that said `711s` and an engineer close line that said
  `11m40s`. `AutopilotReport.wall_s` was written in two places, both normal returns; the second Ctrl-C
  unwinds them (`Autopilot._stamp_clock`, called from `_run_pipeline`/`_run_feature`'s `finally` and from
  the operator-stop path in `run`, monotonic by `max` so an incident-recovered cycle may not report a
  shorter run than it already said). The published `FeatureOutcome` also kept `seq=0` while the live line
  had said `◆ feature 1`: the pipeline builds its frame with `seq=0` and the supervisor filled it in only
  on the return path, so the number now comes from `publish_outcome` — the loop numbers its own features,
  and both paths must agree or the two rows are not the same feature
  (`tests/test_autopilot.py::HardStopAccountingTests`, four tests, one per direction, mutation-checked by
  neutering the stamping).
* **One call-type vocabulary for the screen and the ledger.** The same 26-call engineer was `24 reads`
  on its close line (everything that is not a write) and `14 reads` in the cost ledger
  (`metrics.OBSERVE_CALLS`) twenty lines apart. `metrics.call_tally`/`call_phrase` are now the only
  answer, and a call that neither read the project nor changed it is said as `5 neither` rather than
  folded into "reads" (`tests/test_factory.py::TruncatedSessionTests`, both directions, the ledger figure
  and the screen figure asserted equal).
* **The role's close line may be cut; it may not cut off the part that was the point.** The note was
  taken with `truncate_to(note, 80)`, so rule 9's whole verdict — `nothing was written, so this feature
  is NOT implemented` — landed as `(24 reads, 2 writ…`; it goes through `diag.clip` now (head **and**
  tail, with the accounting), on both planes. And the six-tool tally dropped the rest in silence: 26
  calls billed above a tally that accounted for nine, `fs_read×14` among the missing — the one number
  that says the session read instead of building. Omitted tools now arrive as `[+2 tools, 4 calls not
  shown]` (singular under one, failures counted), and the shown-plus-hidden must add up to the session
  (`tests/test_factory_feed.py::RoleCloseLineHonestyTests`).
* **An un-run measurement is not a measurement that found nothing.** The QA row —
  `{"role": "qa", "ok": true, "turns": 1, "tool_calls": 0, "note": ""}` — was written a second after the
  operator's second Ctrl-C: nothing read, no capture, and the one record that survives the terminal
  says the measurement happened and was content. `RoleRun.unmeasured` now carries the sentence (naming
  *whose* ending it was, so rule 41's person is never booked as the box losing), the marker consults it,
  and the ledger `ok` with it — while a QA that captured its verdict still closes `✓`
  (`test_a_measurement_lane_stopped_before_it_ran_is_not_billed_a_pass`, both directions). This is the
  shape rule 9's timer check could not see: the session was not truncated, and `ok` alone cannot say it.
* **A bootstrap may not invent the defect its own auditor reports** (rule 8, one level down, again).
  `godot_cli_new_project` answered `5 input action(s) are declared with no keys yet` about five actions
  it had *just bound*, unconditionally. The engineer believed its own tool: `godot_cli_project_setting`
  came back *"action 'move_up' already had those bindings; InputMap confirms: InputEventKey:4194306, …"*
  and two `godot_cli_inspect` calls proved the tool wrong — three calls and an engine boot spent on a
  defect that did not exist, inside a 700 s session that shipped nothing. The claim now comes from
  `scan_project` over the bytes as written (the same instrument that later grades the project), an action
  that really is deaf is **named** rather than counted, and an unreadable scan claims nothing as bound
  (`ScaffoldHonestyTests`, both directions).
* **The journal has to say what was asked.** Two engine-seat calls of that feature were journalled as
  `godot_cli_api … args={}` and `godot_cli_project_setting … args={"op": "input_bind"}`, because
  `activity.brief_args` dropped every list and the identity of each call was in one — which class the
  build was asked about, which action was being bound, which file `fs_find` was looking for. A list of
  *names* is identity (`classes: Camera3D, SceneTree (+1)`); one dict in the list makes the whole key a
  payload and it stays out, as `claims`/`cases`/`invariants` do (`tests/test_activity_lane.py`, both
  directions).
* **The backlog is one completion and has to appear in the bill.** The whole ten-feature backlog came
  out of a single strict-json_schema call (`max_tokens=2000`) that reached no ledger: rule 15's omission,
  in the one lane it never covered. `planner.FeatureList` is a `list` that carries `usage`/`wall_s`/
  `calls` (a dict would have been a breaking API change for two numbers), and `Autopilot._bill_planner`
  writes `role=planner` into **the team's own ledger** — unknown tokens when the endpoint said nothing,
  and no row at all when no completion was made (`tests/test_process_lane.py::PlannerBillingTests`).
* **The boot line names a refusal, never a receipt.** `ArchOutcome` has kept `refusals`, `problems`
  (receipts) and `notes` apart since rule 35 for exactly this, and `_arch_reason` read `problems` first:
  the line printed `the design's 'GridManager' had no owner: carried onto …` — a carry the lane did on
  the author's behalf — as *the reason the four gates refused the document*. Refusals first, then the
  gates' own verdicts, then problems; and the whole sentence goes through `diag.clip`, because the hard
  `[:120]` had glued the counter onto the gate's hint (`… hint: declare i, +5 more in …`), which reads
  as a mangled instruction. A pointer to `.gamebuilder/architecture.json` appears only when that file
  exists (`tests/test_architecture_lane.py::BootLineTests`).

**The method note, because it is the part that keeps being true:** every one of these nine was invisible
in the terminal and obvious in the artefact. `run_metrics.jsonl`, `run.json`, `live/beat.json` and the
run log are the only reason the loop can be audited at all — which is why the closing block names the
log's path and its suppressed-line count (rule 44), and why reading them before theorising is still the
first rule of this file.


## Godot gotchas already paid for (do not re-learn them)

- `godot --headless --quit` exits 0 even when an unreferenced `.gd` file is broken → the lint
  harness force-loads every script (`templates/godot/gb_lint.gd`).
- **A memoised capability probe is only safe if its key is the thing the answer depends on.**
  `caps._version_of`/`export_lane` cache on the binary's *identity* — real path, size,
  `st_mtime_ns` and a hash of the file's head — plus a digest of the environment, plus (for
  per-project probes) the workspace. Each part is a bug that happened: path-only keys replayed a green
  export lane after a test wrote a broken forma over the good one in the same second at the same
  size; no env in the key replayed a green answer to `GB_FAKE_SCULTA_APPROX=1`. **Failures are
  never memoised** (a blip must not freeze a healthy box), and `reset_probe_memo()` exists for the
  installer. `Caps(cfg, spawn_probes=False)` is what a *reader* builds: it reports the binary it
  found without booting it — `gamebuilder status` used to boot Godot per row.
- **A shared, already-imported fixture is allowed only because the lane re-checks the cache.**
  `tests/test_godot_lane.imported_project()` builds and imports one project per shape and `copytree`s
  it per test (40 identical `godot --import` passes at ~2 s of engine start-up each was the price of
  the old shape). That is honest only while `GodotCLI._ensure_imported()` compares the *cache
  contents* — `global_script_class_cache.cfg` against declared `class_name`s, and
  `godot_project.importable_assets()` against the `.import` sidecars actually on disk — so a copy
  whose cache does not describe its own files is re-imported instead of trusted. A `.godot` cache
  that is *valid but stale* is the nasty case: it looks like a missing loader, not like a stale cache.
- **`--script` does not register the autoloads.** A game script that names one — `GBSpec.report("score", 0)`, `GBFeel.sfx(...)` — dies with `Compile Error: Identifier not found: GBSpec` under `--check-only --script` and under every harness pass (lint, test, spec, perturb), while the *same line* compiles when the engine boots the game: autoload singletons are registered for a boot, not for a script run. Measured on 4.7.2 arm64. The shorthand is therefore green in play and red under the instruments, which is worse than simply broken — an author who obeyed the hint was refused by its own gauge (rule 42). The portable idiom, and the one every hint now teaches: `_spec = get_node_or_null("/root/GBSpec")` in `_ready()` (never as a field initialiser — `get_node()` with an absolute path outside the tree is an error), then `_spec.call("report", …)` guarded for null.
- A **headless run hears only shallowly**: the audio driver is `Dummy`, and `AudioStreamPlayer.playing`
  *does* turn true for a stream's length while nothing is mixed. `playing` may therefore corroborate
  that `play()` ran and nothing more — which action made which sound comes from the game's `GBFeel.sfx()`
  call, and a future "audio check" must not read `playing` and declare the action covered.
- A hit-stop that freezes `Engine.time_scale = 0` must restore on an **unscaled** timer
  (`create_timer(sec, true, false, true)`); a normal timer is frozen too, and the freeze never ends.
- A `SceneTree` script (`extends SceneTree`) has **no `get_tree()`** — it *is* the tree: call
  `is_paused()` / `get_nodes_in_group()` on self. And because the eval lane's snippets are written by a model
  that is used to Node scripts, `templates/godot/gb_eval.gd` now *defines* `get_tree()` as `return self` — the
  absent idiom cost five role sessions on one live run (two identical failures halt a session, and the fifth
  is where a 26-hour build was killed). `GodotCLI._eval_hint` carries the teaching for what the template cannot
  absorb, because a hint is an instruction: the model reads it as one.
- **A reviewer's evidence budget is a scarce resource, and bookkeeping can starve it.** `git diff` on a repo
  with no commits lists untracked files, and a listing is not a diff: `UnbornDiffEvidenceTests` pins that code
  content reaches the reviewer, that `GodotProject/.gamebuilder/` is filtered at *any* depth, and that 200
  verdict files cannot bury one `.gd`. Read a `(no tracked changes)` as "new project", never as "the author did
  nothing".
- GDScript's `%` has **no `%r`** — a template that uses it dies with "unsupported format character"
  *at the moment it is trying to name the failure*, so the operator gets a crash instead of a
  diagnosis. `%s` and explicit quotes only.
- **…and the same hole for scenes**: an unreferenced `.tscn` with a missing `[ext_resource]`
  target also exits 0 and prints nothing, because nothing loads that scene. `--quit` is not a
  project check. `godot_project.scan_project` (offline) plus the lint's force-`load()` of
  `.tscn`/`.tres` are the two independent oracles; a missing texture that exists but will not
  decode is caught by neither the exit code nor the scan, only by the engine's `load()`.
- `godot_cli_validate` may replay a green verdict (`[cached]`, `data["cached"]`) while the project
  fingerprint is unchanged. Fingerprint *content*, never mtime — rewriting identical bytes must not
  cost an engine pass, and the fingerprint must be taken **after** the passes (validate itself runs
  an import when `.godot/` is absent, so a pre-pass fingerprint never matches a later probe).
- `class_name` resolution needs an import pass first → `_ensure_imported()` before lint/test. A
  cache that *exists but predates a new* `class_name` is the nasty variant: it looks like a parse
  error in the author's file. The check is offline (`global_script_class_cache.cfg` vs declared
  names), which is what makes `godot_cli_eval "Score.new()"` work on first try.
- `Object.get_signal_list()` on an instantiated `Button` reports only Object/Node signals, so a
  real `pressed` connection looks illegal. Ask `ClassDB.class_has_signal(class, signal)`; for the
  "it emits:" hint reverse `class_get_signal_list()` first or you list 12 inherited noise signals
  and truncate the answer.
- Writing `.tscn` by hand is where agents fail silently: a child needs `owner` set **after**
  `add_child`, a saved connection needs `CONNECT_PERSIST`, and a `PackedScene.pack()` of a node
  still parented to the temporary tree produces a file with the whole tree duplicated inside it.
  That is why `godot_cli_scene` exists (`templates/godot/gb_scene.gd`).
- A `-> Variant` function whose block can end without a value is a *parse* error, so a generated
  eval wrapper must append its own `return null` — otherwise the agent is told to fix a file it
  cannot edit (`tools/gb_eval_gen.gd`).
- Godot 4.7 rejects a block that mixes tabs with spaces, so every generated snippet is normalised
  to tabs before it is spliced into a template that already uses tabs.
- `script.reload()` on a script with live instances errors → do not reload.
- Tests report via a single `GB_RESULT {json}` line; zero tests exits 3 and must not be treated
  as success.
- Screenshots need `xvfb-run` + OpenGL (llvmpipe); `--headless` gives you no GL context.
- With the inference server resident, this box idles at ~10.4 GiB MemAvailable — right on the
  watchdog's 10.0 GiB floor — so a 0.5 GiB admission ask fails at random. `tests/test_cli_lane.py`
  pins `GB_CRITICAL_GIB` for its spawned lanes (`LANE_HEADROOM`); the guard's own refusal stays
  asserted in the watchdog tests. Do not "fix" this by lowering the product floor.
- Verified binaries on this host: `Godot_v4.7.2-stable_linux.arm64` under
  `~/Workspace/Playground/prototype_omega/`, and `forma 0.4.6` at `~/tools/sculta/forma`
  (sha256-pinned from the v0.4.6 release; `~/.local/bin/sculta` and `…/forma` symlink to it).

## Toolchain / `make install` gotchas already paid for

- **The asset lane is sculta, and it publishes what the Blender era could not.** The lane used to be
  headless Blender, and blender.org shipped **no** linux-arm64 build at all (every arm64 artefact in
  `Blender4.2` … `Blender5.2` is a `*-macos-arm64.dmg`), so aarch64 ran Ubuntu's distro package with
  a hand-declared numpy — and the export lane produced nothing while `blender -b --python-expr`
  still exited **0**. Sculta (github.com/wrong-nebula/sculta, binary `forma`) is a ~1.7 MB pure-Rust
  headless polyhedral engine with **static musl binaries for both linux architectures**, pinned by
  version *and* sha256 in `toolchain.DEPS` (measured on this box, v0.4.6 aarch64: a beveled
  boolean-cut PBR prop exports to a real glTF GLB in ~2 ms at ~13 MB peak RSS, zero GPU).
- So the gate is a real eval that writes a real `glTF` file — exit 0 **and** the magic bytes on
  disk (`toolchain.EXPORT_PROBE_SCRIPT`, checked by `caps.export_lane`) — never the exit code alone,
  and `forma --version` is not proof of an asset lane either. Forma's exit codes are *meaningful*
  (strict mode refuses an approximate boolean with exit 3 and writes no output), which is the
  opposite of the trap that made the token necessary. Same for downloads: SHA256, magic bytes
  and the ELF `e_machine` against `uname -m` are checked before anything is executed — that is what
  would have caught the x86_64 tarball that used to be the "aarch64" entry in the manifest.
- Transient and permanent are different animals (`toolchain.classify`): DNS/refused/timeout/size get
  retried with backoff, 404/wrong-arch/no-sudo get exactly one attempt. Completed downloads are
  cached in `~/.cache/gamebuilder/downloads`, so `make toolchain` resumes instead of re-pulling.
  `install --net-check` probes the mirrors *before* the sudo prompt and names the resolver in the hint.
- A lane with no supported install path on this host is not in `toolchain.DEPS`; it is recorded in
  `toolchain.UNSUPPORTED`, is *said* once by the installer, and must never be handed an install command
  that could only fail. The Unity lane was removed from the product on this basis (no official Linux
  arm64 Editor, no fake in `tests/fakes`, nothing on the box could ever fail it): the tools, the caps
  probe, the config section, the role grants and the prompt rules are gone, and `toolchain.UNSUPPORTED`
  stays as the place the next such lane is retired rather than quietly deleted from the manifest.
- `tests/fakes/forma` is a **contract**, not a convenience mock: it mirrors the habits of the real
  binary — a version string, `eval --strict --no-fs --json --out` writing a structurally valid GLB
  (POSITION + TEXCOORD_0 + one material, what the real exporter ships after `unwrap()`), and exit 3
  with an `ERR: SCULTA_BOOLEAN_APPROXIMATE` line when strict mode would have to approximate. Give it
  a new behaviour only when the real engine does it, and never let a fake make a broken lane look
  green.
- Exit codes from `python -m gamebuilder.install`: 0 everything asked for is verified present, 1
  something is still missing, 3 the network was the problem (so the fix is `make install` later, not
  new flags).
- **The installer is a module, not a product verb** (`gamebuilder/install.py`, driven by
  `make install`/`make toolchain`/`make doctor`). The one-command cutover deleted `init` and `doctor`
  from the parser but left `make install` calling them, so every bootstrap line printed
  `no such command: 'init'` and a fresh box got a wheel with no engine on it — `MakefileBootstrapTests`
  (both files) now pins the recipes against `make -n`. `toolchain.INSTALL_DOOR` is the single constant
  every install hint is built from (`caps._door`), because a hint is an instruction: the model reads
  `[unavailable] run gamebuilder init` and spends a turn on a command that exits 2. Any new hint naming
  a command must name one `cli.main()` actually accepts.

## Style

- No ceremony in tool output: state the result, then the evidence, then the next action.
- Every file gets a short header comment saying *why* it exists when that isn't obvious.
- Prefer fixing the root cause in the lane that produced the error over adding a workaround layer.
- Do not add dependencies. Do not add a GUI. Do not claim a feature works without a test or a
  captured artefact proving it.
- An install is not "done" because the wheel built. `make install` bootstraps the toolchain and
  `scripts/verify_install.py` audits it by version; a missing required engine fails the audit.

## Missing pieces

`TODO.md` is the honest gap register (vision critique, structured output, playtest harness, audio,
export templates, model-reliability scaffolding, AAA-scope limits). It is deliberately explicit
about what one node cannot do — keep it that way.
