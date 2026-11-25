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
  `godot --headless`, `unity -batchmode -nographics` (under `xvfb-run` when GL init is needed),
  `blender -b -P script.py`.
- Local model: `http://127.0.0.1:8888/v1`, model `qwen3.8-flash-next`, 262 144-token window,
  `MAX_NUM_SEQS=4` → never exceed 4 concurrent completions (the semaphore in `llm/client.py` is
  load-bearing, not cosmetic).
- **One GPU, three claimants.** Heavy device passes (godot boot/screenshot, blender bake, unity
  editor, VLM frame review) take the seat in `safety/gpu.py` and never overlap each other or a live
  completion; the client reports its own in-flight completions, so the gate is not guessing. Any new
  device-spawning lane must take the seat, and the wait must stay **bounded** with a named refusal —
  an unbounded gate turns a wedged sibling into a hung factory. `tests/test_gpu.py` measures max
  observed concurrency == 1 with real threads; keep it that way.
- Runtime is **stdlib-only**. `psutil`/`rich` are optional enhancements and must stay optional.

## Non-negotiable engineering rules

1. **Nothing is "done" until a machine checked it.** Every new capability needs a test that
   exercises the real failure mode, not the happy path. `make test`
   (`python3 scripts/parallel_tests.py`) is the fast lane and `make test-serial`
   (`python3 -m unittest discover -s tests -t .`) is what "green" means; both must pass
   (1386 tests here — the ten in `tests/test_live_endpoint.py` run when the local
   endpoint answers and skip themselves when it does not; +2 more with `GAMERBUILDER_LIVE=1`).
   Measured on this box: **584s serial → 281s once the duplicated engine work was removed → 291s
   serial now (1386 tests) and 231s with the pool**; the floor left is the serialised lane's ~180s,
   not the scheduler.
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
   * `engine` is a *count*, so a `--version` probe or the fake blender in `tests/fakes` (1–4 spawns)
     stays light while a lane booting the real binary twenty times does not. `tests/test_parallel_runner.py` holds the contract: the box lane never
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
   `test_host_lane.py`, and `tests/test_ui_lane.py::SchedulerCliTests` for the three new screens.
   `tests/test_godot_project.py` is the engine-free half of the Godot lane (scanner, parser,
   settings writer) and `tests/test_godot_lane.py` is the half that boots the real 4.7.2 arm64
   binary — a template that does not parse fails there, not in production. Live-endpoint tests are gated behind
   `GAMERBUILDER_LIVE=1` so the suite still runs offline. `tests/test_ui_lane.py` is the only file
   that constructs the REPL and the only one that spawns the real shipped commands (`gamebuilder
   shell`, `gamebuilder factory`, `gamebuilder autopilot`, `gamebuilder vision`, `gamebuilder
   evidence`, `gamebuilder acceptance`, `gamebuilder snapshot`, `gamebuilder steer`, `gamebuilder
   gaps`, `gamebuilder objective`, `gamebuilder host`) against a stub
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
     headless engine passes (godot validate/import/test/screenshot, unity compile, blender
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

## The unattended loop (`autopilot` / `factory`) — invariants not to break

`gamebuilder factory "<seed>"` is the product: one seed in, then an unattended team that never
stops. It is the part of the system most able to burn a GPU and fill a repo with fiction, so:

1. **Sessions are disposable and sequential.** One role session at a time, ever — asserted by
   `GameFactory.max_concurrent_sessions == 1`, because an engine pass and an inference stream
   already contend for the one GB10. Never wire concurrency into the team.
2. **Roles are capability-scoped, and the scope is a data structure, not a paragraph.** A role is
   handed a `ToolScope` over the registry (`Agent.allow_only`, enforced in `execute_tool` as
   `kind=role-scope`): the schemas on the wire, the tool catalogue in the system prompt and every
   dispatch go through it, so a role cannot see, be told about, or call another role's tools — QA
   physically cannot edit what it judges, the artist has no `fs_edit`, and **no role may commit or
   push** (`tests/test_factory.py`). The prose is held to the same rule as the schemas, because a
   name in front of a model is an option in front of a model: briefing units that order a call the
   role cannot make are dropped (`prompts.for_role`), a withheld tool's name is scrubbed even out of
   another tool's own description (`prompts.scrub`), and `Role.deny` exists so a brief may name a
   missing tool **only** where somebody decided to withhold it. The hole this closes: the reviewer's
   brief told it to call `godot_cli_inspect`, the toolkit did not contain it, and every feature paid
   a turn and a `✗ … [role-scope] 0.0s` log line for a call that could never work — while the shared
   briefing ordered all five roles to run the verify pass, the test lane and `git_milestone`, none of
   which any role holds (`tests/test_tool_scope.py` asserts all of it, against the whole shipped tool
   table). A repeated identical refusal is one feed line, not ten (`factory_feed.REFUSAL_KINDS`);
   the count still lands in the role's close line and every event stays on the JSON plane.
3. **The commit is the factory's act.** Evidence is QA's machine-captured verdict, never the
   author's summary; the reviewer's `changes` (strict json_schema) stops a commit — and so does the
   reviewer's *silence*. A dead endpoint, an exception or prose instead of JSON must never read as
   `approve` (`ReviewerConsentTests`): refusing costs a feature, approving on nothing ships a lie
   with a sha on it. There is no fail-open path out of a review that was asked for.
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
   `tool_end`, `ui/factory_feed.FactoryFeed` turns those into one live line naming the role and the
   tool holding the box, and every committed line carries the clock — a minutes-long engine pass and
   a wedged run may not look the same. The feed is a sink: it never raises into the loop, it starts
   no thread past its role, and off a TTY it emits no escapes at all
   (`tests/test_factory_feed.py`, `tests/test_ui_lane.UnattendedLaneEndToEndTests`).
8. **A run that builds forever must be steerable while it runs** (`core/steer.py`,
   `gamebuilder steer`), and the lane has two rules that are not negotiable. Input is posted to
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
    (`core/textures.py`, `blender_cli_generate(textured=true, material_kind=…)`,
    `tests/test_texture_lane.py`). `core/assets.py` counts a material as textured-PBR only if the
    `.glb`'s own material block carries `baseColorTexture`/`metallicRoughnessTexture` (or occlusion)
    plus a normal map — factors are a greybox with a file size attached, and the bar was asking for
    more than the asset lane could produce until this existed. The maps are stdlib PNGs: **tileable**
    (the value-noise lattice wraps at its period, and the normal map is checked at the *border*
    texels — clamping is invisible in the interior), never constant, ORM packed as glTF's
    occlusion/roughness/metallic, albedo sRGB with the data maps **Non-Color** — and the template
    *reports* the colour space it applied, because a normal map left in sRGB is a lighting bug the
    material block never mentions. Two rules this lane keeps honest: colours come from the art bible
    (a tool with its own taste makes every generated game the same slate grey), and generation is
    deterministic per seed so a re-run is reviewable rather than a roulette spin.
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
    `GB_ASSET_LIBRARY_TOKEN`, never a fabricated "no such asset". `init --only asset-library` has no
    binary: it probes `/health` and caches the allowlist's licence texts, and `doctor`'s row comes from
    that stamp — which **expires**, and which must not green a row for a `base_url` it never probed
    (`caps.LIBRARY_STAMP_MAX_AGE_S`; `CapabilityStampTests` holds both). Never wire the library into a
    commit path that takes an evidence string from the model: the receipt is written by the lane that
    pulled the bytes, and the bar reads the files.

15. **The team reads the project once, is convened from data, and bills itself**
    (`core/blackboard.py`, `core/lessons.py`, `core/metrics.py`, `tests/test_process_lane.py`). Five
    disposable sessions per feature used to start with the same handful of tool calls — read
    `docs/STATE.md`, read the git log, list the project, ask what the input map holds — because each
    session was amnesiac and nothing handed the answers over. Three governors close that, and each is
    a *cost* governor: they remove sessions, engine passes and tokens, and none of them can remove a
    gate (all four are opt-out on the CLI: `--no-shared-brief`, `--no-precheck`, `--no-lessons`,
    `--no-cost-ledger`).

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
    * **Memory is data.** `.gamebuilder/lessons.json` records what the machine said — a captured
      failing exit, a named quality breach, an acceptance defect, a scope refusal, a precheck error —
      and `relevant()` ranks retrieval by *this role's tools*, role, kind, repeat count and recency.
      Injected lines are fenced as observations and scrubbed of withheld tool names; a lesson must no
      more move `Agent.allow_only` than a library listing does (`test_a_lesson_never_widens_a_role…`).
      The store is bounded, aggregates repeats instead of appending, and a torn file is preserved as
      `.corrupt` and restarted — a memory that can wedge a run is a new way to fail, not a memory.
    * **The run bills itself.** `.gamebuilder/run_metrics.jsonl` gets one line per role (turns, tool
      calls, how many of them were *reads* — the only number that says whether the shared brief
      earned its keep) and one per feature (status, who ran, who was skipped and why, the captured
      exit, the scorecard, the frame numbers). `gamebuilder status` prints a `team` row and
      `gamebuilder factory` closes with a cost block, both read-only. It is instrumentation, never a
      gate: a ledger that cannot be written is a debug line, and the perf trend (`.regression()`) is
      a flag note rather than a breach because fps measured through llvmpipe has no characterised
      noise floor yet — `TODO.md` keeps that honest instead of pretending it is measured.

16. **The run tells the truth about what it is doing, and the screen only reads it**
    (`core/activity.py`, `ui/live.py`, `ui/factory_feed.py`, `GET /api/live`). The cockpit could say
    *who holds the box* but not *what the team is doing*, which is the difference between a live view
    and a spinner with a clock.

    * **The lane writes, the screen reads.** `ActivityJournal` is opened by `cli._live_run_opened` and
      closed by `_live_run_closed` on **every** exit path — a beat left claiming "the engineer is
      checking the scripts" after the process died is the lie this lane exists to remove, and an
      exception is exactly when somebody is watching. `<project>/.gamebuilder/live/` holds
      `events.jsonl` (bounded, newest kept, torn lines dropped and *counted*) and `beat.json`
      (atomically replaced, `os.replace`, so a poller never reads half a claim).
    * **A beat is a claim, not a fact**: the reader checks the pid in `/proc` and the age against
      `STALE_S`, and refuses a beat whose `dir` names another project. A run that was killed reads as
      *went quiet*, not as *working*; `tests/test_ui_live.py` pins both, and pins that an idle panel
      has `animate False` — the CSS may only breathe under `[data-phase=running]`, because a panel
      that pulses while nothing runs is decoration about liveness.
    * **Facts are stored, sentences are rendered.** The journal keeps tool/args/timing; `ui/live.py`
      renders present and past tense on read, so the wording can change without corrupting a log.
      Every tool in the shipped registry has a plain form in `TOOL_SAY` — asserted against the live
      registry *and* each tool's own JSON schema, because a `{preset}` the tool never receives is a
      sentence that can never be filled, and an unmapped tool stays `technical` and says its own name
      instead of passing at being friendly. Nothing the tail says may contain a word from
      `ui/guide.JARGON`, and the one exception is the tool name in the developer fold.
    * **`brief_args` is the only thing the loop takes from that module** (a pure pruning helper: the
      screen wants `script/player.gd`, not the 4 KB of GDScript being written into it — whitelisted
      keys, scalars only, length-capped, payload keys dropped by name *and* by size).
    * **"You can test it" is measured or it is not said** (`testable_verdict`): the script/scene/key
      counts come from the offline scan, the exit code and test tally from the **captured evidence
      record**, never from the model's summary; an unprobed metric is reported as unknown, and the
      commands it hands over are parsed by the real `build_parser()` in the suite, because a flag
      argparse has never heard of is how "run the tests" becomes an exit-2 shrug. Engine passes stay
      **typed lines** (`godot`, `snapshot`, push, rollback are `CLI_ONLY`) — the panel has no button
      that boots an engine.
    * **It is instrumentation, never a gate.** No module that decides anything imports the journal or
      the camera (asserted by source scan), a fabricated journal changes no scorecard and no
      `Agent.allow_only`, and polling `/api/live` changes zero bytes in the tree and takes no seat.
      The panel's own steering box posts guidance to the existing `steer` key — data, never permission.
    * **The transcript is the terminal's committed line, mirrored once** (`ActivityJournal.line`,
      called from `FactoryFeed._commit`). The browser shows the same words the operator reads — the
      tool chatter, the circuit breaker's `! same file rewritten 12×`, a role's bill of calls — because
      re-rendering them in the front end would be a second voice for one fact. Escapes are stripped at
      write (a browser must never see the paint), the stamp is taken off at read (the row carries the
      clock), and the **volatile heartbeat is never recorded**: it is a repaint, and journalling it
      turns a live view into a log that says only *still here* — pushing the one line that explains a
      stalled feature off the screen. `--json-lines` silences stdout and must still fill the panel,
      which is the only screen then. The tail folds *neighbouring* identical rows into `×N` like the
      terminal (`_collapse`, durations added, newest stamp kept) so twelve `fs_ls` cannot bury a
      feature; `read → edit → read` stays three acts, asserted.
    * **"Nothing is running" names the directory it read** (`Activity.watching`), because that sentence
      is worthless when the real reason is that the panel was pointed at another project. The terminal
      that starts the cockpit may look wider — `live_neighbours` scans siblings only, needs a fresh
      beat, a live pid and an open role session, and prints the `--dir` command that opens the busy
      project. The hint is terminal-side on purpose: the page keeps its jail and must never borrow a
      neighbour's beat (both directions asserted).
    * **The writer stays bounded and cheap**: `MAX_KEPT` is enforced on the *count* as well as the byte
      ceiling (the count was documentation, not a bound, until a test counted), and whether the file
      ends in a newline is asked once per process instead of once per record — re-reading the whole
      journal to inspect its last byte made every event cost a full read of the file it was appending to.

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

## The operator lanes (`console` / `console --serve`) — invariants not to break

v2.0 gave the harness a face. It is the part of the system most likely to become a second
implementation of the harness, so the rules are the same ones the evidence gate enforces, applied to
screens. `tests/test_ui_console.py` holds the keyboard seat; `tests/test_ui_web.py` holds the cockpit.

1. **A screen is a caller, never a control plane.** Every key and every guided button is one argv list
   from a table the server owns (`ui/console.ACTIONS`, `ui/guide.JOURNEY`), handed to `cli.main()`
   through one door (`Console.run_argv`) — so the guard, the jail, the memory admission, the one GPU
   seat and the journal stay in front of it. The cockpit has exactly one writable route
   (`POST /api/action`) which accepts a **key**, or a **step number plus the sentence that step asked
   for**; a body carrying `argv`, `command` or `cmd` is a 400, there is no route that takes a path from
   the page, and there is no key for push/rollback/reset/clean/the shell lane. The page itself is
   asserted free of any command vocabulary of its own, so the JS cannot drift from the parser, and the
   answer a step asks for is **data**: `("new", "{idea}", …)` receives the sentence, and an answer that
   reads like a shell (`; rm -rf /`, `sudo …`, `… && git push --force`) is refused as an answer rather
   than sanitised — the idea never reaches a place where it could be interpreted. Parity is by
   construction and asserted: the web key, the guided step and the typed command produce the same argv,
   and every argv the tables ship is parsed by the real `build_parser()` in the suite (that is how a
   flag that never existed — `--max-features` — was caught here rather than in an operator's terminal).
2. **A read may not manufacture its subject** (rule 8 again, one level up). Polling the panel changes
   zero bytes: no `docs/STATE.md`, no `roadmap.json`, no session log, no engine booted to read a
   version string — asserted by a whole-tree hash before and after. Absence renders as `not measured`
   with the named reason, never as a flattering `0`, and a rung nobody probed is *hollow*, not red:
   the 0→100 meter only counts what was measured, on both sides.
3. **A frame is seen only when vision saw those bytes.** The strip labels a capture *looked at* only
   when `core/vision.review_is_current` passes (sha256 **and** mtime); a PNG sitting in
   `.gamebuilder/frames` earns no badge. Same discipline as the evidence ledger: a file existing is
   not a claim being true.
4. **Numbers come from the lane that earned them.** A feature row in `run_metrics.jsonl` has no
   `tokens` field — roles are billed *while* the feature runs and the row is appended when it ends —
   so the panel attributes role tokens to the following feature row. Reading `feature.tokens` printed
   `0` for every feature ever built, which is precisely the confident zero this project refuses.
5. **It stays on the box, and inside the project.** Loopback bind, checked at construction, with no
   `--host` flag to ask otherwise; a per-launch token compared with `compare_digest` on every request
   including `/` (the index prints the absolute workspace path); artefact reads resolved then checked
   against the project root, so traversal, absolute paths and a symlink inside the tree that resolves
   to `/etc/passwd` are all refusals; the `<img>` route is confined to `.gamebuilder/frames`, because
   an image tag that could name any file survives the token check in a URL. A missing artefact is a
   404 with a reason, never an empty 200.
6. **One action at a time, and a refusal that names the fix.** Actions are serialised under a lock and
   the second tab gets a 409 — `max_concurrent_sessions == 1` is a product invariant and a second
   front end may not launder it away. An occupied port prints the number and the next number; a
   refused bind prints the rule. The panel never raises into a 500 with a traceback: the handler's own
   crash was once a socket closing without a response.
7. **The front door is one sentence, and the wizard measures instead of congratulating.**
   `gamebuilder new "<idea>"` is the way this is meant to be started, and the cockpit opens the same
   way: the project's name, one question, one big button. The flow itself is `ui/guide.JOURNEY` — six
   steps from an idea to something played — and **both screens import it**; the terminal offers the
   current step on `↵`, the browser puts it in the hero. Neither keeps a copy, asserted by identity
   (`web.JOURNEY is guide.JOURNEY`), because two wizards means two truths about whether you have a game.
   Three rules, each asserted:

   * **a step is done when its artefact exists, never because its button was pressed.** Completion comes
     from `_measured()` reading `roadmap.json`, `art_bible.json`, a *green* evidence record, a frame whose
     review matches those bytes, a playtest report — and a press with a runner that runs nothing must
     leave the step unfinished. `None` (nobody measured) is a third state and the screen says why;
     absence is never a tick and never a zero.
   * **a step with no safe command has no button, and says what to type.** Publishing is the operator's
     own act (`safety.allow_push`), so that step carries the sentence and the command, not a button —
     a greyed control that "means push" is how a UI ends up shipping what a human was supposed to decide.
   * **two vocabularies, one set of facts.** `ui/guide.HUMAN` / `JARGON` / `PLAIN` are the operator's
     words (`oracle`→"the check that answers it", `spine`→"how playable it is", `MemAvailable`→"free
     memory") and a test walks the jargon list through the pre-fold page and the terminal board. The
     table is applied to **labels**; the read model writes its own sentences plainly in
     `ui/viewmodel.py`, because a table that rewrites prose turns honest text into word soup ("no
     evidence ledger" → "no what we actually saw record" is what the first draft did, and the test for
     it now asserts the sentence *and* the filename). The developer fold is not a stub: `d` shows the
     spine, the claims queue, the cost record, the seat and the file each number came from — from the
     same state, not a second fetch. `S.sections` appears in both renderers and `get("/api/state")`
     appears once.

8. **Still headless.** The box opens no window, needs no display, and serves one self-contained
   document: no CDN, no remote font, no build step (asserted — `http://` appears in the page only as
   `127.0.0.1` and the SVG namespace literal). Rendering the panel takes no device seat and no completion; it draws fine with the
   endpoint down, which is what keeps it out of the box lane.

## Godot gotchas already paid for (do not re-learn them)

- `godot --headless --quit` exits 0 even when an unreferenced `.gd` file is broken → the lint
  harness force-loads every script (`templates/godot/gb_lint.gd`).
- **A memoised capability probe is only safe if its key is the thing the answer depends on.**
  `caps._version_of`/`export_lane` cache on the binary's *identity* — real path, size,
  `st_mtime_ns` and a hash of the file's head — plus a digest of the environment, plus (for
  per-project probes) the workspace. Each part is a bug that happened: path-only keys replayed a green
  export lane after a test wrote a broken blender over the good one in the same second at the same
  size; no env in the key replayed a green answer to `GB_FAKE_BLENDER_NO_NUMPY=1`. **Failures are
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
- A **headless run hears only shallowly**: the audio driver is `Dummy`, and `AudioStreamPlayer.playing`
  *does* turn true for a stream's length while nothing is mixed. `playing` may therefore corroborate
  that `play()` ran and nothing more — which action made which sound comes from the game's `GBFeel.sfx()`
  call, and a future "audio check" must not read `playing` and declare the action covered.
- A hit-stop that freezes `Engine.time_scale = 0` must restore on an **unscaled** timer
  (`create_timer(sec, true, false, true)`); a normal timer is frozen too, and the freeze never ends.
- A `SceneTree` script (`extends SceneTree`) has **no `get_tree()`** — it *is* the tree: call
  `is_paused()` / `get_nodes_in_group()` on self.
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
  watchdog's 10.0 GiB floor — so a 0.5 GiB admission ask fails at random. `tests/test_ui_lane.py`
  pins `GB_CRITICAL_GIB` for its spawned lanes (`LANE_HEADROOM`); the guard's own refusal stays
  asserted in the watchdog tests. Do not "fix" this by lowering the product floor.
- Verified binary on this host: `Godot_v4.7.2-stable_linux.arm64` under
  `~/Workspace/Playground/prototype_omega/`.

## Toolchain / `make install` gotchas already paid for

- **blender.org publishes no linux-arm64 build at all.** Every arm64 artefact in `Blender4.2` …
  `Blender5.2` is a `*-macos-arm64.dmg`. On aarch64 the asset lane is Ubuntu's native `blender`
  package **plus `python3-numpy`**: the deb never declares numpy, `io_scene_gltf2` imports it, and
  the export lane produced nothing while `blender -b --python-expr` still exited **0**. Verified on
  this box: blender 4.0.2 arm64 + python3-numpy, `blender -b -P templates/blender/generate_mesh.py`
  → 2948-byte GLB with `glTF` magic.
- So the gate is the `GB_EXPORT_LANE_OK` token (`toolchain.EXPORT_PROBE`), never the exit code, and
  `blender --version` is not proof of an asset lane either. Same for downloads: SHA256, magic bytes
  and the ELF `e_machine` against `uname -m` are checked before anything is executed — that is what
  would have caught the x86_64 blender tarball that used to be the "aarch64" entry in the manifest.
- Transient and permanent are different animals (`toolchain.classify`): DNS/refused/timeout/size get
  retried with backoff, 404/wrong-arch/no-sudo get exactly one attempt. Completed downloads are
  cached in `~/.cache/gamebuilder/downloads`, so `make toolchain` resumes instead of re-pulling.
  `init --net-check` probes the mirrors *before* the sudo prompt and names the resolver in the hint.
- Lanes with no supported install path here (Unity on arm64) are not in `toolchain.DEPS`; they live
  in `toolchain.UNSUPPORTED`, print as `n/a` in `doctor`, and the install audit must never offer a
  `gamebuilder init --only <name>` command that could only fail.
- `tests/fakes/blender` is a **contract**, not a convenience mock: it mirrors the habits of the real
  binary, including the ones that hurt (exit 0 when the embedded script raised). Give it a new
  behaviour only when the real engine does it, and never let a fake make a broken lane look green.
- Exit codes from `init`: 0 everything asked for is verified present, 1 something is still missing,
  3 the network was the problem (so the fix is `make install` later, not new flags).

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
