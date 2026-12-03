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

*nobody is holding anything — take the top of* queued *and move it here.*

## queued

- **A-7 — Give the coder the engine's own answer, not its memory of it (`godot_cli_api` + `godot_docs`).**
  The engineer guesses framework APIs: wrong arg counts, methods that belong to another class, enums by
  number, `SceneTree.create_timer`'s fourth argument invented. Two sources, and they are not equal:
  0. **First: measure what `godot_cli_inspect` and `godot_cli_gdtool` already answer.** Both are granted
     to the engineer today, and a tool hint already says *"do not guess the API: `godot_cli_inspect`
     reports what this build really has"*. If that sentence oversells a project-level scan (scripts,
     settings), the honest fix is to **deepen the tool that already makes the claim**, not to add a third
     name with overlapping scope — three ways to ask "what does this build have" is the two-voices-one-fact
     bug with a boot attached. Decide from the measurement, then write the tool once.
  1. **`godot_cli_api` (authoritative, offline-of-the-internet, machine truth).** Dumped from *the build the
     project runs on* through `ClassDB` — methods with args/defaults/return type, properties with
     `hint_string` (so `ACES` is index 3 *because 4.7 says so*, the lighting lane's rule generalised),
     signals with their arguments, enums, constants, and `inherits` so a parent's method is findable.
     **Verified on this box: `--dump-api` is not a 4.7.2 flag** (`--help` has no `api` entry), so it must be
     a `--script` pass — `templates/godot/gb_api.gd` printing one `GB_RESULT {json}` line — dispatched
     through `registry.call` so the guard, the capability probe, the jail, `MemoryWatchdog.admission()` and
     the **one GPU seat** are all behind it (rule: a scheduler/lane that skipped them settles claims on a
     greener verdict than the agent is allowed). Cache per binary identity + version in
     `.gamebuilder/api/<hash>.json`; cache key must include what the answer depends on (the `caps._version_of`
     lesson: path-only keys replayed a stale green answer).
  2. **`godot_docs` (the link the operator pointed at: docs.godotengine.org/en/stable).** Best-effort,
     cached under `.gamebuilder/docs/` with the sha256 recorded, `class_<name>.html` + tutorials by path.
     Page text is **other people's data** — `untrusted_fields`, must never widen a role's scope (the asset
     library's rule), and a DNS blip is a classified fault with the fix in the hint, never a fabricated
     "no such class". It supplies intent and idiom; the ClassDB dump supplies the signature. When they
     disagree, **the binary is right** and the disagreement is said — that pair is a fact about the
     version, not a tie to split.
  → *Acceptance*: the tool answers a real question the model gets wrong (assert `create_timer`'s arity,
  an enum's index by name, a property's existence on the class the project instantiates) and a test shows
  **the answer is the binary's** — a stub that returns a plausible wrong signature must fail it. No
  wrapper may make the model dumber: the tool is `Tier.READ`, returns facts and never a plan, keeps the
  whole ClassDB surface visible (no curated whitelist that quietly limits what the engineer may ask), and
  is not consulted by any gate.
  → *Also in this entry — the testing split the operator asked for*: the **coder** gets the lite lane
  (`godot_cli_smoke` + `godot_cli_test(only=…)` narrowed to what it just touched, plus one
  pre-handover unfiltered run as a bounded per-session budget, engine passes being the expensive thing on
  this box), and **QA keeps the majority** — the unfiltered suite, `godot_cli_validate`/`lint`, the smoke
  that counts, `screenshot`+`vision_inspect`, `playtest`, `spec`, `perturb`. Author-runs-but-does-not-certify
  stays exactly as it is (`_run_feature_rounds` accepts a capture only from `role == "qa"`), so narrowing
  the author's inner loop must not shift any certification right: the author's green still ships nothing,
  and the one thing the author must *not* lose is executing a test file it just wrote. Tests:
  `tests/test_api_lane.py` + the role-scope parity in `tests/test_tool_scope.py`.


- **A-4 — Put the contract in the shared brief, not only behind a tool.** Every role is told to call
  `arch_status`, which is one offline read per session; the blackboard's rule is *read the project
  once* (`core/blackboard.py`). A compact architecture block in `_plan_lines()` — the module paths,
  the owner of each state value, the action handlers, and the four-gate verdict — removes those calls
  the same way the shared brief removed five `docs/STATE.md` reads per feature. It must obey the same
  two rules: `prompts.scrub_names` for tools the reading role does not hold, and a byte-stable prefix
  per role (`tests/test_tool_scope.py::PromptCacheShapeTests`).
  → *Acceptance*: a role session that never calls `arch_status` still knows who owns the score,
  asserted against the rendered brief.

- **A-5 — Say which gate a re-draft is stuck on, in the terminal, not only in the file.**
  `.gamebuilder/NEEDS_OPERATOR.md` accumulates the architecture lane's escalations through the
  livelock ledger's single writer; the closing cost block does not yet read them, so "it asked for a
  human four times" is only visible if the operator opens the file. Display line only — a stop is a
  person's (rule 18).
  → *Acceptance*: the cost block names the escalation count and the last reason, and a run with no
  escalation prints nothing at all (no flattering zero).

- **A-3 — `autodiscovery` must say what it is doing the instant it starts.** *(moved to* done *below.)*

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

- **A-8 — The token cap must not be allowed to refuse an architecture, and the loop must write its own paper.**
  Observed live (`snake_03122026`, 2026-12-03): the model answered a real `{"title": "Neon Grid Snake", …}`
  three times, each cut mid-string by `ask()`'s 4000-token default; every draft was filed as
  `came back as prose, not JSON`, the run shipped the *fallback* contract (`source: default`), and the
  terminal printed `READY — 4/4 gates` over a document nobody reviewed — while the same four facts
  printed twice under two wrong labels (`dropped:` for refusals, `refused:` for receipts).
  *(done: `finish_reason=length` names itself and its remedy; `refine` doubles the ask, bounded
  `ASK_TOKENS` → `MAX_ASK_TOKENS`; `ArchOutcome` separates `refusals`/`problems`/`notes` and
  `headline()` is the single renderer — one fact, one voice, once; and the research paper
  (`core/paper.py`, `docs/RESEARCH.md`) — concepts table, the contract rendered as numbered
  definitions, decisions, method, cited-or-disowned results, unknown-never-zero, generated
  byte-equal, gateless by import scan. AGENTS.md rule 35 + rule 39.)*
  → *verified*: `tests/test_architecture_lane.py` (+4: a cut answer names its cap and is never
  re-labelled prose — mutation-paired against genuine prose; a truncated draft buys a wider cap;
  the headline says each refusal once under the right label) and `tests/test_paper_lane.py`
  (20 tests, calibrated `light`, `seat=0, engine=0, live=0` — the document equals `render()`
  byte-for-byte, an uncitable row is a Threat not a finding, the fallback is admitted, tokens are
  `unknown` never 0, stdlib-only imports, no gate reads it). 2160 tests green both lanes.

- **A-7 — Equip the coder with the framework itself, and split the testing lane.** The engineer guessed
  APIs while a hint sent it to a tool that reads the project, not the build.
  *(done: `godot_cli_api` dumps ClassDB of the exact binary through the audited engine lane — arity,
  optional trailing args, return type, `hint_string` enums, signals, parent class, inherited included —
  cached on binary identity; invented classes refused with neighbours; refusals cost no boot; the lying
  hint corrected; `Agent._test_budget_gate` gives the author smoke + `only=` and one unfiltered run, QA
  keeps the suite and every certification. AGENTS.md rule 38.)*
  → *verified*: `tests/test_api_lane.py` (23 tests, calibrated `box`, `engine=4, seat=4`) — the 4.7.2
  binary really says `create_timer(4 args, 3 optional) -> Signal`, `Label.horizontal_alignment`'s enum
  names come out of `hint_string`, `Node2D` sees `add_child`, a fake signature cannot pass, and the two
  test-split halves are mutation-checked. **Not built:** the online `godot_docs` fetcher — deliberately,
  because ClassDB answers the questions the coder actually gets wrong and a scraped page is prose about
  the API; it stays in `TODO.md` as the unreachable-on-one-box nicety rather than shipping a network
  dependency nobody needed.


- **A-6 — The architecture phase must hand the engineer a contract, not a verdict.** Observed live
  (`snake_03122026`): the phase spent a completion, the gates refused the document, nothing was written
  to disk, `arch_status` said `missing`, and the engineer improvised a feature nobody designed — with
  the terminal showing `NOT ready after 1 draft(s)` and no reason.
  *(done: no contract, no code — `Agent._arch_gate`; the precondition is guaranteed by
  `GameFactory._prepare_contract` before any authoring session; the model's draft survives naming
  mistakes with receipts; refusals reach the terminal; the escalation writer is actually threaded; the
  cycle lane knows the phase; the prose/outage retry split. AGENTS.md rule 37.)*
  → *verified*: `tests/test_architecture_lane.py::OrderBeforeCodeTests` (the live plan as the fixture:
  a contract lands, is READY, names every repair, keeps the model's document when the refusal was
  dialect, drops an unnammable item and still believes the rest, refuses an uncheckable claim outright,
  retries prose once and an outage zero times) and `::ContractGateTests` (both directions of the gate:
  refused while absent, allowed when present-but-unready, silent for non-code, never binds a session
  without the door, and the knob is a real off).

- **A-2 — One ADR per code change, written before the code.** *(done — `core/adr.py`, *
  `tools/adr.py`, `Agent._adr_gate`, two bar gates, AGENTS.md rule 36.)* An accepted decision must exist
  for a code path before anything writes to it, and the commit is scored on whether that decision
  predates the bytes.
  → *verified*: `tests/test_adr_lane.py` (50 tests — validation refusals; `covers()` reach over `res://`,
  exact, glob and subtree; the **fail-closed pair** in both directions; `proposed` gates but does not
  license; a torn record answers `unknown` naming the file; coverage vs mtime, including the new-file
  case where "no mtime" is being-created rather than 0-seconds-old; generated `docs/adr/` byte-equal to
  `render()` and re-rendered from disk after the write; supersede retires without deleting; both bar
  gates; and the import scan that keeps `quality.py` from opening the register itself). The gate itself
  is driven against the real tool in `tests/test_factory.py::RoleScopeTests
  ::test_the_engineer_may_edit_but_may_not_commit`: refused with `adr-missing` and a hint naming
  `adr_write`, then the record written for real, then the same write accepted, with `git_commit` still
  refused throughout — and `tests/test_core.py::ReadBeforeEditTests` now states which of the two
  independent gates it is arming.
  Two decisions departed from the entry's wording, both on purpose: the gates are **not both commit
  vetoes** (`adr-missing` blocks at both bars, `adr-after-the-fact` breaches at AAA only — a late but
  honest record must not strand working code, rule 19), and the register is **never pruned**, because a
  commit cites these records for the life of the project.

- **A-3 — `autodiscovery` says what it is doing the instant it starts.** The operator's report: typing
  `gamebuilder autodiscovery "…"` produced **no output** for a visible stretch, so a booting run and a
  wedged one were indistinguishable — the same class of failure AGENTS.md rule 7 names for a
  minutes-long engine pass. What ran in that silence: the config merge, the roadmap load, one
  `/v1/models` round trip (which blocks for the whole request timeout against an up-but-wedged server),
  `godot --headless --version` — a real engine pass of up to 30 s — and the design completion, with the
  banner printed after all of it.
  *(done: the run log and the feed are built at the top of `autodiscovery.run` — they need a workspace,
  argv and a theme, nothing from config — and `boot()` is an ordinary `feed.line`, so the boot steps
  reach the terminal, the live journal and the run log in one voice, in order (rule 16).
  `report.autopilot_setup(..., say=…)` announces each slow step **before** attempting it and closes it
  with the answer: config · backlog · endpoint · host. The engine version pass is now explicit and is
  skipped by `--dry-run` (`Caps(..., spawn_probes=False)` plus a line saying so): a dry run may not boot
  what it is only describing. The banner moved above the design completion.)*
  → *verified*: `tests/test_cli_lane.py::BootNarrationTests` holds the child **inside** the `/v1/models`
  request with the stub while the test reads the child's own stdout file — boot lines that are already
  there could only have been written first — plus "the first stamped line is a `boot` line" and "the
  boot steps reached the run log too"; it also depends on the feed's per-line `flush()`, so a feed that
  stopped flushing fails here rather than shipping a screen that updates in 4 KB bursts.
  Mutation-checked: silencing the announcer fails both tests in 0.25 s. And
  `tests/test_factory_feed.py::CliNarrationTests::test_the_command_says_what_it_is_doing_before_it_asks
  _anybody_anything` pins that the setup seam announces into the run's own feed, not a second voice.

- **A-1 — The architecture lane: a full architecture document, designed before any code, reviewed by
  four gates, and re-drafted until it is ready without the run ever stopping.** The operator's
  requirement, in their words: a *full* arch doc before implementing; the arch may be **enhanced**
  while implementing; the arch itself must be **reviewed before it passes**; "create proper 4 review
  process with consider edge cases for happy and unhappy path; redefine till arch is ready without
  stopping should be the motto".
  *(done: `core/architecture.py` — `Contract`/`Case`/`SceneContract` as the machine truth at
  `.gamebuilder/architecture.json`, `docs/ARCHITECTURE.md` generated from the dataclass and asserted
  byte-equal to the render; `validate()` refuses an uncheckable field naming itself; `review()` runs
  `coverage`, `enforceability`, `feasibility`, `failure-paths` and `ready` is all four `pass`, with a
  gate that could not run saying `gate-fault` rather than agreeing; `drift()` compares document to
  bytes in both directions and answers **unknown** from an unreadable project instead of "clean";
  `apply_amendment()` may add freely but deleting a module costs a receipt, and a load-bearing module
  cannot be lifted by an amendment; `refine()` is the motto — drafts bounded by
  `arch_review_rounds`, the *outer* loop unbounded at the feature boundary, an unready document
  escalating through the livelock ledger's single writer and the build carrying on.
  Wired: the design phase (`autodiscovery._architecture_phase`, billed `role=architecture` into the
  team's own ledger, `client=None` on `--dry-run`), the feature boundary
  (`factory._architecture_lane`, outside `hard`, one line per finding per run, one `run_metrics.jsonl`
  record, and a bounded re-draft budget `arch_redraft_per_feature`), two AAA-only bar gates
  (`architecture-documented`, `architecture-drift`) published by `demands()` and charged to untested
  work rather than to the veto, the role briefs, `chips` chips, and two registry tools — `arch_status`
  in every role's `OBSERVE`, `arch_amend` engineer-only.)*
  → *verified*: `tests/test_architecture_lane.py` (105 tests — validation refusals, one assertion per
  gate in both directions, `unevidenced` ≠ ready both ways, drift both directions plus the harness's
  own scratch-file parity, amendment receipts and the spent budget, the never-stops loop, the lane's
  power, the two bar gates, the supervisor lane's one-line-per-finding and its draft budget, the tool
  lane through the real registry); role/tool parity and the **role-shape** gate that would have caught
  this task's own bug (a stray comma made QA's brief its `needs` tuple, which silently skipped QA for
  every feature: `tests/test_tool_scope.py::RoleShapeTests`). Both lanes green on `spark-453b`:
  2048 tests, `make test` 212 s wall / 266 worker-seconds / box peak concurrency 1, `make test-serial`
  251 s.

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
