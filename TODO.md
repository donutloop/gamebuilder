# gamebuilder — TODO (live)

> **Removed, not deferred:** the Unity lane (tools, `caps` probe, config section, role
> grants, prompt rules, `.gitignore`/LFS patterns, guard policy) left the product — no
> official Linux arm64 Editor exists, there is no fake in `tests/fakes`, and nothing on
> this box could ever fail it, which is the same class of claim this register refuses
> elsewhere. The installer is `python -m gamebuilder.install` (`make install`,
> `make toolchain`, `make doctor`); the old `gamebuilder init`/`doctor` verbs died with
> the one-command cutover and their hints are now built from `toolchain.INSTALL_DOOR`.

Status legend: `[ ]` pending · `[~]` in progress · `[x]` verified

- [x] **M0** Scaffolding: package layout, `pyproject`, config layer, CLI parser, `doctor` host probe
      → *verified*: `gamebuilder --help` parses every subcommand under subprocess
      (`tests/test_ui_lane.py::VisionCliTests.test_every_subcommand_is_reachable_without_becoming_a_shell_brief`
      walks the real parser), `tests/test_config_surface.py`, `tests/test_install_audit.py`.
- [x] **M1** LLM client: stdlib SSE, delta tool_call reassembly, `reasoning` channel, `enable_thinking` toggle, backoff, 4-slot semaphore
      → *verified*: 21 offline tests + 8 live tests against `Qwen4-35B-FP8` (`tests/test_llm.py`, `tests/test_live_endpoint.py`)
- [x] **M4b** MCP lane (Blender addon / Unity AI Assistant bridge): stdlib JSON-RPC stdio + streamable-HTTP
      → *verified*: 21 tests vs `tests/fakes/mock_mcp_server.py`, incl. hang/dead-server/500/SSE paths
- [x] **M2** Session + context: JSONL entry tree, `CompactionEntry`, 70% trigger, `docs/STATE.md` writer, cut-point/keep-recent
      → *verified*: `core/session.py` (tree with `parent`, `add_compaction(summary, first_kept_id, …)`),
      `core/context.py` (trigger reads server-reported `prompt_tokens` when the endpoint gives them,
      estimate otherwise), `Journal.write_state`. `tests/test_core.py::ContextTests` + `::JournalTests`.
- [x] **M3** Safety: path jail, command guard, headless-only enforcement, memory watchdog (tiers + admission control)
      → *verified*: `safety/sandbox.py::WorkspaceJail` rejects traversal, absolute paths, symlink and
      sibling-prefix escapes (`tests/test_core.py::JailTests`); deny-list and permission defaults in
      `::GuardTests` / `::PermissionDefaultTests`; `safety/watchdog.py` tiers + `admission()`; plus the
      device seat (`safety/gpu.py`, `tests/test_gpu.py`) and the evidence gate (`core/evidence.py`).
- [x] **M4** Tools: fs, shell, git_manager, unity_cli + log parser, blender_cli + `docs/ASSETS.md` provenance, docs
      → *verified*: `tests/test_asset_lane.py`, `tests/test_godot_lane.py` (real 4.7.2 arm64),
      `tests/test_ui_lane.py`; the Unity lane is a driver only — see M7 for the template gap.
- [x] **M5** Agent loop: Observe→Plan→Act→Verify, batched edits, circuit breaker→`docs/ERRORS.md`, milestone commits
      → *verified*: `core/agent.py` + `core/circuit.py` (`tests/test_core.py::AgentLoopTests`), and the
      unattended variants in `tests/test_autopilot.py` / `tests/test_factory.py`. Verification is the
      honesty boundary: a commit needs `last_verify_verdict` *and* a captured evidence record.
- [x] **M6** REPL: raw-mode line editor, live status bar (RAM/GPU/ctx%/milestone), slash commands, approvals, `/think`
      → *verified*: `ui/repl.py` (readline history + completion), `ui/status.py` (tiered row that keeps
      the clock at 48 columns), `tests/test_ui_lane.py` spawns the real `gamebuilder shell`, and
      `tests/test_ui_planes.py` asserts what the row is allowed to claim.
- [x] **M7** Templates (blender/godot), stdlib unit tests, README, end-to-end verification
      → *partly*: `templates/godot/` (`gb_lint.gd`, `gb_assert.gd`, `gb_harness.gd`) and
      `templates/blender/` (`generate_mesh.py`, `generate_batch.py`) exist and are exercised by the real
      lanes; the unit-test/README/end-to-end parts are green. The Unity half of this item was **dropped
      with the lane**: a template set for an engine that cannot be installed, faked or failed on this box
      is not an open item, it is fiction waiting to be believed.
- [x] **M-GODOT** **`godot_cli` — the engine that actually works on this box (P0, highest value).**
      → *verified*: 21 tests in `tests/test_godot_lane.py` against real Godot 4.7.2 arm64, incl. import,
      script-coverage lint, boot validate, assertion harness, perf monitors, PNG frame capture, guard.
      **Finding:** the operator's documented gate `$GODOT --path project/ --headless --quit` exits **0**
      with a syntactically broken `scripts/bad.gd` in the tree, because `--quit` only compiles scripts a
      loaded scene references. `validate()` therefore runs two passes: a force-`load()` lint of every `.gd`
      (regression-tested: reports `res://scripts/bad.gd:2`) and the boot pass. Worth upstreaming to their AGENTS.md.
      **Same hole, second shape (measured):** an unreferenced `scenes/levels.tscn` whose `[ext_resource]`
      points at a script and a texture that do not exist also exits **0** and prints nothing — the scene is
      never loaded, so nothing ever resolves those paths. `validate()` now adds a third, engine-free pass
      (`godot_project.scan_project`, exposed as `godot_cli_audit`) that parses `project.godot`/`.tscn`/`.tres`
      and names `file:line` + the missing `res://`; the lint pass force-`load()`s scenes and resources too, so
      there are two independent oracles. The test asserting it is
      `tests/test_godot_lane.SceneIntegrityTests.test_validate_fails_even_though_the_boot_pass_passes`
      (`boot_ok: true`, `scan_ok: false` — that pair is the whole point).
- [x] **M-GODOT-WORKFLOW** **The agent could only ever rebuild the whole project blind (P1).**
      Everything readable about a project went through an engine boot, and the only write path for a scene
      was `fs_write` of `.tscn` text. Both were fixed on the same principle: the engine already knows the
      answer, so ask the engine instead of making the model guess.
      *read*: `godot_cli_inspect` (project/scenes/scene/scripts/settings/input/refs) and `godot_cli_audit`
      are offline — no engine, no GPU seat, no tokens — and answer "what script is on this node", "who
      references this file before I rename it", "is the input map playable".
      *author*: `godot_cli_scene` (create/add/set/attach/connect/remove) writes scenes through
      `PackedScene.pack()` + `ResourceSaver.save()`, so a malformed `.tscn` is not a thing the model can
      produce; a wrong property name comes back with the real ones, a wrong signal with the engine's own list.
      *probe*: `godot_cli_eval` runs a snippet inside the project (scene booted, N frames pumped, timeout,
      snippet-relative line numbers) so "what does this function actually return" is one call, not a guess.
      *settings*: `godot_cli_project_setting` edits `project.godot` (main scene, autoload, input binding)
      and proves an input binding by reading `InputMap` back inside the engine — a hand-written
      `physical_keycode` that Godot cannot parse used to be silently unplayable.
      *cost*: an unchanged project replays the last green verdict (`[cached]`, fingerprint over everything
      the engine reads) instead of re-taking the one GPU seat; `godot_cli_test(only=…)` narrows a run and
      says so (`narrowed: true`, "not the whole suite").
      → *verified*: 47 offline tests in `tests/test_godot_project.py` + the engine-backed classes in
      `tests/test_godot_lane.py` (`SceneIntegrity`, `SceneAuthoring`, `Eval`, `Inspect`, `ValidateCache`,
      `TestFilterAndProfile`, `ProjectSetting`, `TemplateParse`, `Chip`) against real Godot 4.7.2 arm64.
      *Still open:* scene **instancing** (`[ext_resource type="PackedScene"]` nesting) is read by the scan
      but not written by `scene_op`; and `godot_cli_eval` refuses `OS.*`/`DirAccess.remove_absolute` by
      pattern, which is a policy on a trusted-lane tool, not a sandbox.
- [x] **M-VISION (capture half)** Frame capture works: `xvfb-run` + OpenGL 4.5 **llvmpipe** produced a real
      1152×648 PNG of a scene. Remaining: the `vision.inspect` tool that feeds frames to the multimodal model.
      Verified today: `Godot_v4.7.2-stable_linux.arm64` runs `--headless --script` on this node, and the
      operator already ships a Godot 4.5+ GDScript project (`prototype_omega/cybersnake3d`) whose AGENTS.md
      defines the verify gate as `$GODOT --path project/ --headless --quit`.
      Build: `validate` (headless `--quit`, parse GDScript `Parse Error`/`Invalid call`/`Script error` with
      file:line), `import` (`--headless --import`), `run_tests` (`--headless --script` harness + gdUnit4/GUT),
      `export` (`--headless --export-release`, after templates install), `profile` (`Performance.get_monitors()`
      → fps/draw-calls/verts/mem per milestone), `screenshot` (xvfb-run + `get_viewport().get_texture()`).
      Encode their AGENTS.md Godot-4 rules into the system prompt (no `return` in `fragment()`, no `:=` with
      mixed-type ternaries, `@onready`, CanvasLayer ordering, overlay `mouse_filter = 2`,
      `hint_screen_texture`, `render_mode unshaded`). Acceptance: agent edits a `.gd`, `validate` returns
      file:line diagnostics, loop fixes them, milestone commits only on green.
- [x] **M-VISION** **See the game: screenshot → multimodal critique loop (P0).**
      A frame now goes to the endpoint as OpenAI `image_url` parts and comes back as
      **strict json_schema data** — `blank`, `readable`, `observed`, `matches_brief`, `missing[]`,
      `severity`, `fix` — judged against the GDD's own `## Art Direction` words, never against taste,
      and written beside the frame as `<frame>.review.json` carrying the frame's sha256.
      Surfaces: `vision_inspect` / `vision_status` tools (QA + artist carry them; QA's prompt now says
      screenshot → `vision_inspect`, and a blank frame is FAIL whatever the tests say) and
      `gamebuilder vision [shot] [--ask …] [--probe] [--json]`, which goes through the *same*
      `VisionTools` the agent calls — a debug command may not print a greener answer.
      The refusals are the feature: a 1×1 or 200-byte "screenshot" is rejected **before** the endpoint
      is billed, a non-image is rejected, an unparseable reply is **no verdict** rather than a default
      "looks fine", and the quality bar gained `frame-reviewed` (blocking at `aaa`, note at `slice`)
      plus `frame-not-blank` (blocking at **any** bar — the case where we looked and the answer was
      "nothing is rendering"). A review counts only for the bytes on disk: re-capture the frame and
      the old critique stops being evidence.
      → *verified*: `tests/test_vision.py` (30 tests) — the parts-array payload, `thinking=False`, the
      strict schema, the GDD text reaching the prompt, all four refusal kinds, the sha256/mtime
      invalidation, watchdog refusal costing no inference slot, jail refusal of an outside frame, and
      the quality gate at both bars; `tests/test_ui_lane.VisionCliTests` (6) run the shipped command in
      a subprocess (incl. the exit-code contract 0/1/2 and the artefact left on disk); and
      `tests/test_live_endpoint.py::test_i` against the real `Qwen4-35B-FP8` — captured verdict on
      a 160×160 pseudo-random card: "random multicolored static noise … no discernible shapes",
      `matches_brief=false`, severity `blocking`, 494 tokens in 4.4 s.
      *Still open:*
      reading `blank` back into the artist's own loop rather than only QA's. Not yet captured on this box:
      one real `godot_cli_screenshot` → `vision_inspect` pass on `cybersnake3d` — the watchdog refused the
      3 GiB engine pass at ~11.5 GiB MemAvailable (correctly, per the host floor), so the on-project frame
      review is still an unrun test rather than a claim.
- [x] **M-AUTOPILOT** **Seed a game idea once; the system runs itself forever (P0 — the product shape).**
      Operator supplies exactly one thing: a seed prompt. From then on, unattended: pick **exactly one
      feature**, implement it, machine-verify it, `git commit` (+ push if opted in), **throw the session
      away**, open a fresh one, re-derive the backlog from the state the last one left (git +
      `docs/STATE.md` + `.gamebuilder/roadmap.json`), repeat. Infinite by default; bounded by explicit
      stops (`--features`, `--minutes`, `.gamebuilder/AUTOSTOP`, Ctrl-C, memory floor). **Session amnesia
      is the feature**: a compacted transcript is a rumour, a ledger is a fact.
      → *verified*: `tests/test_autopilot.py` (72 tests) drives the supervisor with fake sessions and
      asserts the failure modes: a "done" claim with no verify pass does not move the ledger; a green
      verify with no commit does not either (both halves required); every feature gets its own session
      file with `resume=None`; an honest `roadmap_skip` is never silently un-blocked back into the queue
      (that bug livelocked a declined feature); same-error repeats halt while different failures back off;
      the memory floor and PSI refuse to start another feature; push only when opted in, only for a
      verified feature; a corrupt ledger is preserved at `.corrupt`, never wiped; the CLI plans a build in
      a bare directory with the endpoint switched off.
- [x] **M-FACTORY** **A virtual team, not one agent in five hats (P0).**
      `gamebuilder factory "<idea>"` runs each feature as `designer → engineer → [artist] → QA → reviewer
      → commit`, one disposable session per role, **strictly sequential** (one GB10, 4 sequence slots —
      `max_concurrent_sessions == 1` is asserted, not promised). Author ≠ verifier is a capability, not a
      policy: each role is handed a `ToolScope` over the tool table — the schemas on the wire, the tool
      catalogue in its system prompt and every dispatch go through it — so a role cannot see, be told
      about, or call another role's tools: QA has no write tools and the artist has no `fs_edit`.
      Briefing prose is held to the same rule (a rule a role cannot obey is dropped, a withheld tool's
      name is scrubbed, and `Role.deny` is how a withholding is declared), because a name in front of a
      model is an option in front of a model.
      No role may commit or push — the factory
      does it, with QA's captured verdict as evidence and the reviewer's strict-JSON `approve|changes` in
      the path. Endless: an empty queue triggers a replan, not an exit.
      * **The implementer runs the suite it wrote** (`godot_cli_test` in `ROLES["engineer"].allow`).
        It authors `tests/test_*.gd` with `fs_write` and used to be handed every engine pass *except*
        that one, so a brand-new test file was executed for the first time in QA's session: a typo in
        a test arrived as a gameplay failure, was filed in the lesson store as `verify-fail` against
        the mechanic, and cost a rework round (engineer + QA + reviewer = three sessions, three engine
        passes, three completions) to fix a character. `Role.deny` exists so that a withheld tool is a
        *decision* somebody recorded; this one was nobody's decision, it was drift. What keeps author
        ≠ verifier intact is the commit gate, not blindness — `_run_feature_rounds` takes a capture
        only from `r.role == "qa" and r.verify_tool`, so the author's green or red reaches neither the
        bar, the evidence ledger nor the sha, while `godot_cli_screenshot`/`vision_inspect` stay on
        QA's side of the line (a self-captured, self-reviewed frame is the hole that actually launders
        a verdict). → *verified*: `AuthorSelfTestLaneTests` (self-run ships nothing, the committed
        claim is hashed from QA's log, an author's verdict decides nothing in either direction) and
        `AuthorSelfTestScopeTests` (the dispatch is real, the withheld half is still withheld, and a
        role that never wrote the code is still refused the lane).
      → *verified*: `tests/test_factory.py` (72 tests) and `tests/test_tool_scope.py` (20 tests) —
      scope refusals, role ordering, session disposal,
      sequential execution, QA-without-verdict and review-blocked commits, the artist genuinely absent
      (not simulated) when Blender is missing, per-role crash isolation, push opt-in, plus the quality-bar
      battery in `core/quality.py`: zero tests passing is not green, unfinished markers block at both bars,
      unmeasured fps blocks at `aaa`, missing asset provenance blocks.
      **The metric the operator set — "super awesome AAA"** — is implemented as a measured bar, not an
      adjective: `slice` gates honesty (blocking today), `aaa` adds fps / frame-time / draw-call / frame
      gates and is scored on every feature (`--bar aaa` makes them blocking). Honest ceiling unchanged:
      one node ships a vertical slice with AAA *technique*, never AAA *scope* — see M-AAA-2027 below.
- [ ] **M-AAA-2027** **The tools a 2027 AAA pipeline expects and this harness does not have yet (P1).**
      Not a wishlist — the gaps between "agent writes scripts" and "agent authors a presentable build":
      * **Geometry/materials:** `assimp` conversion, `gltf-transform`/`gltfpack` (Draco), LOD/decimate pass,
        Cycles bake → diffuse/normal/rough+AO, UV atlas, PBR **material authoring** (not just meshes).
      * **Textures:** `ktx`/BasisU + `astcenc` compressed textures with a per-platform transcode test.
      * **Image/vector:** `imagemagick` (mipmaps, atlases, normal-map from height), sprite-sheet packer.
      * **Audio:** `sox` SFX synth, `ffmpeg loudnorm` (EBU R128), `fluidsynth` + soundfont music, piper VO,
        mix buses + a loudness test that fails the milestone when breached.
      * **VFX/anim:** particle/VFX-GPU authoring, video→mocap BVH → retarget (no owner since the
        Blender lane was replaced — see M-ANIM), importer rig config.
      * **Engine systems:** input map, save/load + schema version, localisation table, NavMesh/pathfind,
        dialogue graph, camera-rig and screen-shake presets, HUD/layout templates.
      * **Frame debugging:** `renderdoccmd` capture, GPU counters, shader compile-time budget; a frame-time
        p95 assertion, not just an average fps.
      * **Native:** `clang`/`ccache`/`ninja` for GDExtension/C++ lanes; deterministic build IDs.
      Honest ceiling stays in the README: AAA in 2027 is hundreds of people and licensed middleware; one GB10
      node ships a **vertical slice with AAA technique hygiene**, never an AAA scope. Each tool added here
      needs the gate that proves it (see M-ASSETPIPE's `GB_EXPORT_LANE_OK` precedent), not just an apt line.
- [~] **M-UI-2026** **Two output planes: a 2026 interface for humans, JSONL for agents (P1).**
      The CLI may be *fancy* — that is the human plane — as long as the agent plane stays cheap and stable.
      *Done* (`ui/factory_feed.py`, `ui/chips.py`, `ui/status.py`, `tests/test_factory_feed.py`,
      `tests/test_ui_planes.py`):
      * **Unattended lanes** name the role and the in-flight tool on one volatile line with
        turns/tokens/budget, stamp every committed line with the clock, bill each tool call to the
        role that ran it, and emit no escapes off a TTY. Free RAM appears only near the watchdog
        floor (10 GiB, the host's real threshold) — a healthy number redrawn every second is
        wallpaper. When the endpoint refuses, `↻ empty · retry 3/4 in 2s` takes the state slot and
        **expires** after 5 s rather than claiming the present from thirty seconds ago.
      * **One writer per line, one voice per fact**: a `logging.warning` routed through the feed
        clears the volatile line, commits itself, and repaints (`ScreenOwnershipTests`); the LLM
        client logs its own back-off at WARNING only when nobody is watching the live line.
      * **One row renderer** (`factory_feed.outcome_row`) feeds both the timeline and the summary
        block, and the costs it prints are the **team's** — accumulated in `_run_role`'s `finally`
        and billed in `_feature_pipeline`, so a failed feature reports what it consumed instead of
        `0t 0c 0s` (`TeamCostTests`).
      * **`gamebuilder sessions`** reads the receipts the summary points at: what each session cost
        (messages, tool calls, milestones, halts) and `--show <id>` for a transcript; an id nobody
        recorded exits 1 and names the next command.
      * **The shell's live row** now carries engine · model · MemAvailable + watchdog tier · ctx %
        (server-reported when the endpoint reports) · GPU util · the GPU seat holder · the current
        ledger feature · turns/tool calls/tokens this session · wall clock + session elapsed. It is
        *tiered*: an 80-column window loses the asset count and the brand before it loses the clock,
        which is the field that answers "is it stuck" (`StatusBarRowTests`).
      * **Verdict chips** (`ui/chips.py`): `tests 12/12 ✓`, `validate ✓ 0 errors`,
        `frame 1152×648 UNREVIEWED`, `committed a1b2c3d`, `vision ✗ blocking`. A chip is printed only
        from the tool's own `data` (whitelisted keys) or from the engine's own prose; nothing was
        measured ⇒ `tests ?/0  (no tally — that is not green)`, never a plausible 0/0.
      * **The agent plane**: `--json-lines` / `GB_OUTPUT=json` on `autopilot` and `factory` replaces
        the human screen with one JSON object per event (`feature`, `role_start`, `tool`, `role_end`,
        `quality`, `released`, `refused`, `stopped`, closing `report`) so a supervisor never parses
        colour or English. `report.exit_code` is asserted equal to the process exit code.
      *Reasoning is folded, deltas stream incrementally, and a HEAVY pass announces itself on a pipe
      the moment it starts.*
      * **The operator's own screens** (`ui/viewmodel.py`, `ui/console.py`, `ui/web.py`): the terminal
        console is the keyboard seat, and `gamebuilder console --serve` draws the same read model as a
        localhost cockpit in the operator's browser — the ascent (0→100 with *hollow* rungs for what
        nobody measured), the seat (who holds the GB10, for how long, how many of the four model slots
        are busy), the game so far (frames labelled **looked at** only once vision reviewed those
        bytes), and the team's bill. Neither screen owns a control path: one shared `ACTIONS` table,
        every action an argv through `cli.main()`, no key for push/rollback/reset/clean/shell, loopback
        bind with a per-launch token, artefact reads inside the jail. `tests/test_ui_console.py` and
        `tests/test_ui_web.py`.
      *Still open:* unified diffs for tool arguments instead of truncated dumps; a spinner that names
      the *argv* of the running subprocess (the feed names the tool and its elapsed time, not the
      command line); per-feature budget in the shell row (the factory feed has elapsed-vs-budget, the
      shell does not); `rich`-path parity checks (the ANSI fallback is currently the only path).
      *Colour truth:* `rich` stays optional; `NO_COLOR`/`TERM=dumb`/not-a-tty degrade to plain lines
      without losing a field — asserted, not assumed.
      Acceptance: `tests/test_ui_planes.py` asserts the row's fields, the tiering at 100/80/64/48
      columns, the chip semantics including the no-measurement case, and that the JSONL plane is
      parseable end-to-end from the shipped CLI; `tests/test_ui_lane.py` keeps the shell assertions.
- [x] **M-LIVE** **What the loop is doing this second, and what the game looks like (P1).**
      The cockpit could name the seat holder but not the work: `building a feature` is not a sentence
      a game developer can act on, and the frame strip only had pictures on the days the model decided
      to look at its own art. Both are now the loop's own act, written by the lane that runs and read
      by the screens.
      *The live journal* (`core/activity.py`, `ui/live.py`, `GET /api/live`, `tests/test_ui_live.py`):
      `events.jsonl` + an atomically-replaced `beat.json` under `.gamebuilder/live/`, opened and closed
      by the run (never by the panel), bounded, torn-line tolerant, and read back through `/proc` — a
      killed run reads as *went quiet*, an idle panel does not animate. Sentences come from
      `TOOL_SAY`, which is checked against the live registry **and** each tool's own schema (a
      placeholder the tool never receives is a sentence that can never be filled), and an unmapped
      tool stays technical instead of passing at being friendly. "You can test it" is read from the
      offline scan plus the captured evidence record — never from prose — and the commands it prints
      are parsed by the real `build_parser()`; engine passes stay typed lines.
      *The camera* (`core/shots.py`, `gamebuilder factory --no-shots/--shots-per-run/--shot-gap`,
      `tests/test_progress_shots.py`): one picture per feature at the seam where QA has just measured
      the build, taken **through the registry** so the guard, capability probe, jail, memory admission
      and the one GPU seat stay in front of the engine boot. Bounded three ways, believed through its
      bytes (dimensions from the PNG header, deleted or non-PNG files recorded as failed shots with
      their reasons), labelled *looked at* only when vision reviewed those exact bytes, and read by no
      gate anywhere — a photograph is for the human.
      *The transcript* (`ActivityJournal.line`, fed by `FactoryFeed._commit`, drawn by `gb-log`): the
      browser shows the lines the terminal prints — the tool chatter, the circuit breaker's warning, a
      role's bill of calls — mirrored once by the writer instead of re-worded by the page. The volatile
      heartbeat is never recorded (a log of *still here* buries the one line that explains a stalled
      feature), `--json-lines` still fills the panel, and the tail folds neighbouring identical calls to
      `×12` the way the terminal does. An idle panel names the directory it read, and `console --serve`
      points at the sibling project that is actually busy; the page still reads one directory only.
- [x] **M-STEER** **Talk to a run that is already running (P1).**
      The unattended lanes were *stoppable* (Ctrl-C, `.gamebuilder/AUTOSTOP`, `Autopilot.stop()`) and
      they were *watchable*, but nothing in between: once a seed was in, the only way to change the
      course was to stop it and start another. The line that gave it away was
      `· turn cap reached after 18 turns — work is incomplete` — the run knew exactly what it had not
      finished, kept the evidence in a session file, and asked nobody. `Agent.run(steering=…)` existed
      with no caller: the seam was there, nothing fed it.
      *Now* (`core/steer.py`, `gamebuilder steer`, `tests/test_steer.py`):
      * **The file is the interface** (`.gamebuilder/steer.jsonl`), because an unattended lane may be
        in a pipe, under `cron`, or in another window, and a queue that survives all three is the one
        that is actually usable. `gamebuilder steer "…"` posts; `--list` shows what waits and what was
        heard; the exit code plus a `next:` line carries the refusal when a note is empty, oversized,
        malformed, or an `extend` with no number in it.
      * **Three seams**, because the operator cannot know which one they are aiming at: the feature
        boundary, each role's opening brief (role-addressed notes reach only that role), and *between
        turns* of the session running now. Delivery is the **loop's** act, receipted in
        `.gamebuilder/steer.jsonl.delivered` — heard once, by one role, in posting order; two seams
        draining one note means the model is told the same thing twice.
      * **Guidance, not privilege.** Notes arrive in the brief labelled as operator guidance and say
        in the same breath that they grant no tools and no permissions; QA's `allow_only` is asserted
        unchanged against a note reading "you may commit now". Role scope, the guard, the evidence
        gate and the quality bar are untouched by this lane.
      * **Bounded.** Kinds are closed (`note|feature|skip|extend|stop`), notes are capped in length,
        per-turn count and per-run guidance volume; `--extend` is clamped per note and continuations
        are capped per feature, so no operator — and no `while true` — makes a session endless. A
        capped feature still reports `partial`: the rope buys a second attempt, not a rewritten verdict.
      * **Visible**: `← operator donutloop · → qa check the pause menu…` on its own stamped line, and
        `⌨ 2 queued` on the live line, because typing is not the same as being heard.
      * **Degrading**: a torn line is reported and never delivered; an oversized queue is refused
        rather than read; an exception from the lane narrates and the feature keeps building. A broken
        input pipe is not a reason to stop a healthy run.
      * **The shell is steerable too, by just typing.** During a turn the REPL reads stdin as well,
        receipts the line (`↳ heard: …`) and feeds it to the same `steering=` seam on the agent's next
        turn; a note the turn never asked for surfaces as the next instruction rather than colliding
        with the prompt as raw keystrokes (`test_ui_lane.LiveTypingTests`). On a pipe no reader starts,
        because a thread eating stdin next to `gamebuilder run "…" | tee` is a bug, not a feature.
      *Still open:* a mid-session interrupt that can *stop* a tool in flight rather than only advise
      the next turn; per-role `--extend` credit in the feed so the operator can see who still has
      rope; and an `autopilot`-mode equivalent of role-addressed notes that survives a mid-run
      `--turns` change.
      Acceptance: `tests/test_steer.py` — inbox ordering/exactly-once/receipts/refusals, loop effects
      on real ledger + credit state, brief delivery per role, the turn seam's cap, the cap-extension
      path and its bounds, the permission-by-prose attack, plus the feed line and the CLI exit codes;
      `tests/test_ui_lane.py` for the shell's half.
- [~] **M-AAA** **Ship at quality: a look target that can fail you, and an art budget that is measured (P1).**
      "Make it AAA" is a mood; the technique AAA is built from is a set of numbers somebody has to
      refuse on. Two artefacts now exist for that, both offline — no engine, no GPU seat, no tokens:
      * **The look target** (`core/art_direction.py`, `.gamebuilder/art_bible.json` →
        `docs/ART_BIBLE.md`, `gamebuilder art`, `art_bible`/`art_status` tools): palette in hex, a
        key-to-fill ratio, a post stack, camera FOV, readability rules, a **feel contract**
        (`hit_stop_ms`, screenshake budget, coyote time, one SFX per player action) and a frame
        contract (`fps`, `frame_ms_p95`, `draw_calls`). The tool *refuses* a target it cannot enforce
        — a 1:1 key:fill, a palette of words, a missing fps target — because an unmeasurable target
        launders a taste verdict into a gate. The designer role authors it; every role's brief carries
        the part it can act on; the doc is generated from the data so the two cannot drift.
      * **The art budget** (`core/assets.py`, `assets_audit`, `gamebuilder assets`): triangles from a
        `.glb`'s accessor table, megapixels from PNG/JPEG/WebP/BMP/TGA headers, materials counted as
        textured-PBR or not, LOD coverage as advice. Breaches name the file and the number; an asset
        that cannot be parsed is a breach, never a zero. Cross-checked against the engine's own report on
        the same exported file (14 tris either way).
      * **The gates** (`core/quality.py`, at `--bar aaa`): `asset-budget`, `asset-hygiene`, and four
        `look-target-*` checks — all breach on *absence*, and the frame numbers come from the bible's
        `perf` rather than a config default nobody chose. Visual verdicts are stamped with the frame's
        sha256 **and** the target's fingerprint (`vision.target_stamp`), so editing the palette
        invalidates every previous review instead of approving the new look on the old review's ticket.
      *Verified*: `tests/test_assets.py` (17: byte order, the `BIN\0` chunk tag, OBJ fan triangulation,
      embedded textures, unreadable-is-a-breach), `tests/test_art_direction.py` (14: enforceability,
      doc/data agreement, per-role briefs), `tests/test_aaa_lane.py` (24: tools through the Harness
      registry, jail refusals, chip honesty, factory evidence wiring, stale-target refusal, CLI exit
      codes) — each with a mutation check behind it.
      *Still open (and what one GB10 will not pretend to)*:
      * **[done] Textures the agent can author.** The AAA bar was demanding textured PBR while the
        asset lane could only set Principled *factors* — a gate nobody could pass is a bug wearing a
        standard's clothes. `core/textures.py` now synthesises **tileable albedo / normal / ORM** maps
        from the art bible's palette (pure stdlib: a hand-rolled PNG encoder, deterministic per seed),
        and `sculta_generate(textured=true, material_kind=metal|panel|rust|stone|rock|circuit|
        energy|cloth)` binds them: sculta's `mat()` is factors only, so `core/glb_textures.py`
        writes the maps into the GLB's JSON chunk the way any exporter would — ORM packed
        (G=roughness, B=metallic) into `metallicRoughnessTexture` + `occlusionTexture`, data maps in
        linear slots, albedo sRGB — so the exported `.glb`
        carries `baseColorTexture` + `metallicRoughnessTexture` + `normalTexture` and the audit stops
        calling it placeholder art. The claims that make them assets rather than decoration, each with
        a test and a mutation behind it: the noise lattice wraps at its period (`_hash2` boundary
        equality), the field is continuous across the seam (limit at 1⁻ equals the value at 0), the
        normal map is the *wrapped* derivative checked at border texels against an oracle written
        independently in the test (clamping survives interior checks), no map is constant, ORM keeps
        the glTF channel convention, and the export **reports** the colour space each map landed in.
        Verified against the real 4.0.2 arm64 binary, with an untextured control case that must still
        breach — otherwise "the audit passed" only proves the audit is asleep.
      * **[done] The post stack used to be prose.** `godot_cli_environment`
        (`templates/godot/gb_env.gd`, `gamebuilder godot light [--apply]`) now writes the bible's
        tonemapper/glow/SSAO/SSR/sky/ambient/grade and a key/fill/rim rig into the scene through the
        engine, saves it, and **re-reads the saved file in a second pass** — so `asked` and `measured`
        are compared rather than trusted, and a property the engine would not hold is a mismatch that
        fails `--bar aaa` (`lighting-in-scene`). Enum values come from the build's own `hint_string`
        (`ACES` = 3 because 4.7 says so, not because a Python file said so); an unknown name is a
        refusal that lists the ones this build offers. `.gamebuilder/env/<scene>.json` is the artefact,
        and a read-back from an earlier feature does not gate this one. Verified against real 4.7.2:
        `tests/test_lighting_lane.py` (28) asserts the saved `.tscn` re-reads with the bible's numbers,
        that an unlit scene is *reported* unlit, that a bad enum name is a named refusal, and that a
        read-only scene cannot report a green lighting pass.
      * **[done] Feel is verified.** `godot_cli_playtest` (`templates/godot/gb_playtest.gd` +
        `gb_feel.gd`, judged by `core/feel.py`, `gamebuilder godot playtest`) presses the project's own
        mapped actions through `Input`, pumps real process frames, and samples the tree —
        `Engine.get_process_frames()/get_physics_frames()`, `Engine.time_scale`, `SceneTree.is_paused()`
        and the camera's per-frame delta — so the bible's `feel` numbers are measured: a 60 ms hit-stop
        promise that never freezes time is a **fail** naming the promise, a camera that kicks 3.1 units
        in one frame breaches the shake budget, and a freeze longer than `hit_stop_ms_max` is called
        what it is — a hang, not a beat. Verified on real 4.7.2 with two fixtures (one that implements
        the contract, one that implements none) so the lane cannot go soft, and mutation-checked nine
        ways: making a silent sound claim "pass", hardcoding the hit-stop verdict, or un-sampling the
        camera/time_scale each turned the owning test red.
        *What it deliberately cannot do, said out loud:* a headless run hears only shallowly. The audio
        driver is **Dummy** — `AudioStreamPlayer.playing` flips true for a stream's length (measured:
        9 of 30 frames for a 50 ms clip) while nothing is mixed, so it proves `play()` and not that the
        action had the right sound. Which action made which sound comes from the game's own
        `GBFeel.sfx("jump")`; where that call is missing the verdict is `unevidenced` and the `aaa` bar
        refuses on it. A gate that rewarded silence would ship a silent game. Coyote time and input buffering are the same story — measurable only if the game
        reports the forgiveness window (`GBFeel.event("coyote_granted")`), otherwise unevidenced.
      * **[done] Borrowed art, with the receipt to prove it.** `core/library.py` +
        `gamebuilder assets search|vendor|library` reach the open toolbox (59k assets: 21k models,
        31k sprites, 2.9k materials, 1.4k HDRI, 2.5k audio/music — 54,681 counted ready when this was
        written) over its public API, and the artist role searches it before synthesising a prop.
        Borrowed art is where a loop can lie without noticing, so the lane is built out of refusals:
        a licence off the allowlist, a CC-BY record whose credit line never reached `docs/CREDITS.md`,
        bytes that are not the file they claim (an HTML landing page under a `.glb` name), a sha256
        that does not match, a catalogue that overstates its triangles — each refuses **and deletes**,
        and a receipt exists only for what passed. The unit is a *variant*, not a file: a material is
        its whole map set (five JPEGs for ambientCG, filed under `baseColor`), and the `preview`
        variant — a decimated mesh with postage-stamp maps — is refused at the `aaa` bar instead of
        being quietly taken because it was the cheapest. The download cache keys on the URL, because
        two materials both called `texture.png` are not each other's swapped mirror. Library prose
        (titles, tags, creators: the API's own `untrusted_fields`) is quoted data and cannot move
        `allow_only`. `library_state()` re-hashes every file before a commit
        (`gamebuilder assets library --receipts` prints the same check), so a vendored asset edited
        afterwards is drift rather than a shipping feature.
        *Verified*: `tests/test_library_lane.py` (61) against `tests/fakes/patch_api.py`, a contract
        mirror captured from the live endpoint and including the habits that hurt (403
        `sign_in_required` rather than 404, an HTML page under a `.glb`, a catalogue that lies about
        its triangle count), plus the install probe and the vendor path run against the real service
        (`GB_LIVE_ASSET_LIBRARY=1`). Installed by `gamebuilder init --only asset-library` — a `net`
        step: probe `/health`, cache the allowlist's licence texts — and reported by `doctor` from a
        stamp that expires, not from hope.
      * **Audio is still the open half (M-AUDIO).** No SFX generation, no mix bus, no loudness target.
        The playtest can now *count* sounds and refuse a silent action; it cannot yet tell a good one
        from a beep. The cheapest AAA tell left in this file.
      * **Feel is specified, not verified.** The contract exists (`feel`), QA is told to fail on it, and
        no measurement backs that yet — a headless input-driven playtest (`gb_harness.gd` already pumps
        frames and reads monitors) that asserts "the jump did not eat input" and "impact produced
        audible/SFX + shake events" is the missing half.
      * **Audio lane absent** (M-AUDIO): SFX generation, one mix bus, a loudness target, and a check
        that every player-visible action has a sound — the cheapest AAA tell there is, and the loop is
        blind to it.
      * **No mocap, no baked-GI farm, and no *scanned* assets.** The 4K PBR library part of this line
        is paid for — `assets vendor` pulls measured, licensed, textured materials and models from the
        open toolbox (Poly Haven, ambientCG, Kenney, SimReady) and the bar re-hashes them. What one
        GB10 still will not do is mocap and a baked-GI farm: the target stays a coherent, well-lit,
        well-optimised style held to on every feature.
- [x] **M-REWORK** **The fix pass gets the diagnosis it was convened for (P1), and the cached prompt
      prefix is pinned.** Both came out of the run's own billing rather than out of a hunch
      (`.gamebuilder/run_metrics.jsonl` on a real build, 7 features):
      * *before*: the rework engineer averaged **6.9 turns / 15.3 tool calls — 13.9 of them reads — /
        373 s**, longer than the implementation pass it was meant to repair (4.1 / 9.0 / 8.6 / 202 s),
        7/7 such sessions >70% reads, because `_run_role` handed it the identical brief while the
        reviewer's `file:line` and QA's captured exit code were sitting in memory;
      * *after*: `factory._rework_brief` puts both in its brief — the machine facts from the captured
        Record (and a tally nobody measured says *unknown*, not `0 passed, 0 failed`), the reviewer's
        sentence fenced as data and `scrub_names`-ed, and the instruction to prove it with the
        unfiltered test lane (which is what the engineer's `godot_cli_test` grant is for).
        `ReworkHandoffTests` holds it, including `git_milestone` in the reviewer's prose coming back
        scrubbed with `allow_only` unmoved, and the rework staying engineer → QA → reviewer.
      * *the expensive thing nobody was watching*: every turn re-sends the role's system prompt plus
        its schemas (~10k tokens, ~500k per feature), which the resident server may only reuse while
        those bytes are identical. `PromptCacheShapeTests` pins byte-identity per role across sessions,
        sorted tool order, and no clock/pid/scratch-path in the prefix — mutation-checked, because the
        failure mode is silence plus a prefill bill.
      * **considered and rejected for now: a within-session read memo** (a second `fs_read` of an
        unchanged file returning a pointer instead of the body). Not worth its risk here: the model is
        local on the DGX Spark and **there is no per-token bill**, so a repeated read costs a file open
        and some context pressure — not money — while the thing it would save is the cheapest thing the
        loop does. It is also a *cache*, the one shape this codebase has been bitten by twice (a Godot
        import cache that is "valid but stale", a replayed capability probe), and it would have to
        invalidate on compaction or it would tell the model "that text is already in your transcript"
        after the transcript had summarised it away. If a run ever shows compaction pressure from reads
        (`reads` in the cost ledger plus `compactions`), it comes back with a sha check, a named refusal
        when either hash is unreadable, and a test that an edit between two reads returns fresh bytes.
      * **the read-before-edit gate instead** (`Agent._blind_edit`, `safety.read_before_edit`): an
        agent editing bytes it never read writes `old_text` from memory, and that guess is what costs
        an engine pass to discover. Refuses with `kind=read-first` and a hint naming the unlock; reading
        or writing the file yourself unlocks it; a non-existent path still gets the tool's own answer so
        the gate can never dead-end a run. Refusals are counted apart from failures
        (`circuit.REFUSAL_KINDS`, `max_refusal_repeats`) so a guard saying no twice cannot halt a healthy
        feature, while a session hammering one refused call still stops. → *verified*:
        `tests/test_core.py::ReadBeforeEditTests` (7, mutation-checked).
      * **the team now bills its own inference** (`metrics.billed`/`add_tokens`, `RoleRun.tokens`,
        `FeatureOutcome.tokens`, `report.cost_lines`). The terminal has always printed a live `N tok`
        while the ledger recorded `"tokens": 0` for every role in the team lane — `_run_role` read the
        turn counts and dropped the token fields — and the reviewer's strict-JSON verdict and QA's
        acceptance answer were billed nowhere at all. An endpoint that reports no usage now makes the
        figure *unknown*, and one unknown contributor keeps the whole run's figure unknown; the closing
        cost block says `tokens unknown — the endpoint reported no usage` instead of a flattering zero.
        → *verified*: `tests/test_factory.py::LedgerBillingTests` (2), both lanes green at 1273 tests
        (275s serial, 198s wall / 286 worker-seconds, box peak concurrency 1).
      * **the box now bills itself too** (`Agent._note_box_pass`, `RoleRun.engine_passes`,
        `metrics.role(engine_passes=)`, `report.cost_lines`). "How many engine passes did that feature
        cost?" is the question an operator on one GB10 asks, and it used to be answered by
        `name.startswith("godot_cli_")` — which billed `godot_cli_inspect` (an offline read: no engine,
        no seat, no GPU) as a boot, and did not bill `godot_cli_eval`, which really does start Godot. The
        real ledger showed it: a reviewer session reading the project reported 13 "engine passes", while
        the claim this whole file makes — *every heavy pass queues for the seat* — could not be checked
        from the run's own numbers. An engine pass is now whatever took the seat, sampled from
        `safety/gpu.py` around the call, so it cannot drift and it catches a lane that boots something
        indirectly; a session that never sampled the gate reports *unknown*, never a silent 0 (same rule
        as `tokens`). The feed's refusal list was the same disease one layer out — `read-first` went into
        `core/circuit.py` and never reached `feed.REFUSAL_KINDS`, so the read-before-edit gate painted the
        same red line up to eight times per session; the feed now imports control's set, and a drift test
        fails if a kind is ever in one list and not the other.
        → *verified*: `tests/test_core.py::BoxPassAccountingTests` (4, mutation-checked),
        `tests/test_factory.py::BoxPassLedgerTests` (2), the two cases in
        `tests/test_process_lane.py::CostLedgerTests` (and the pre-existing
        `test_the_ledger_can_tell_reading_from_doing`, which had to be corrected from 2 passes to 1 — it was
        asserting the bug), `tests/test_factory_feed.py` drift guard, and the scheduler's own version of
        it in `tests/test_broker_executors.py::SchedulerWorkLaneTests` (the `gaps work` lane bills the seat
        its engine oracle really took, and gives the free scan 0); both lanes green at 1283 tests
        (277s serial, 198s wall / 286 worker-seconds, box peak concurrency 1).
      → *verified*: `tests/test_factory.py::ReworkHandoffTests` (4), `tests/test_tool_scope.py::PromptCacheShapeTests`
        (3, mutation-checked), both suites green at 1262 tests (275s serial, 200s wall / 288 worker-seconds,
        box peak concurrency 1) — see the two follow-ups below.
- [x] **M-STRUCTURED** **Strict `response_format` json_schema everywhere the model answers a question (P1).**
      Four lanes now ask rather than scrape: the planner (`feature_plan`), the factory reviewer
      (`review`), the vision critique (`frame_review`) and — new — **acceptance criteria**
      (`acceptance_review`, `core/acceptance.py`). The last one is the one that mattered: the planner
      already wrote "coins increment score" into the ledger and nothing ever checked it, so a feature
      shipped because the engineer's own tests went green.
      Now QA's session answers one row per criterion, with an `evidence` string, and:
      * `met: true` with an empty `evidence` is **not credited** — an unevidenced tick is the model
        agreeing with itself;
      * no report (dead endpoint, prose instead of JSON, `{"criteria": []}`) is **no verdict**, and
        the quality bar reports every criterion as unchecked rather than reading silence as consent;
      * the report records the sha256 of the criterion list it answered, so a reworded criterion makes
        yesterday's verdict stale, and the file is hashed into the evidence record — rewriting it after
        capture shows up as drift and stops the commit;
      * `major`/`blocking` defects refuse at every bar; a feature with **no** agreed criteria is not
        blocked by this gate (nothing was agreed is not the same claim as everything passed).
      → *verified*: 28 tests in `tests/test_acceptance.py` (schema strictness, the five ways a tick is
      not a check, the stale-report case), 11 in `tests/test_factory.py::AcceptanceGateTests` (the whole
      route: ledger → QA → disk → quality bar → gate, including a verdict rewritten after capture),
      8 CLI tests in `tests/test_ui_lane.py::AcceptanceCliTests` (`gamebuilder acceptance`, exit codes
      0/1/2), and one live test (`test_j_the_served_model_answers_acceptance_criteria_as_schema_data`).
      **Captured on this box** (483 tok, 4.4 s): given a verify log with one PASS and one FAIL, the
      served model returned `met: true` with `test_jump.gd:test_space_jumps PASS`, `met: false` for the
      midair-double-jump criterion, and a `major` defect ("Double jump prevention logic is failing the
      acceptance test", repro included) — i.e. it read the failing test and refused, unprompted.
- [x] **M-EVIDENCE** **Evidence ledger / anti-hallucination gate (P0).**
      `.gamebuilder/evidence.jsonl`, written by **the lane that ran the engine pass** (the Agent
      captures at verify time, hashes the log the pass just wrote) and read back by
      `gamebuilder evidence [--last N] [--verify] [--json]`. A claim may not become a commit unless
      its artefacts exist, hash, and still say what the pass said — so the four ways a milestone
      used to lie are now refusals that name themselves:
      * nothing on disk behind "tests pass" → *no artefact was captured: the claim has no source*;
      * a log path the pass only claimed to write → *… never existed*;
      * a log edited or deleted after capture → *… changed after capture / is gone* (this is what
        `--verify` re-hashes, and what `qa`'s captured record is checked against before the factory
        may commit);
      * a non-zero exit wearing a green tally → *godot_cli_test exited 3*, never green.
      The factory appends the claim **before** committing and binds the sha afterwards — appended,
      never edited, because an audit trail you can rewrite in place is a rumour — and the commit
      trailer carries `Evidence-Id: ev-000042` beside `Verified-by:`. `gamebuilder status` grew an
      `evidence` row that reads "none recorded" on an unproven project instead of looking clean.
      → *verified*: `tests/test_evidence.py` (15) — capture-at-verify-time hashing, the four refusals,
      append-only ids surviving a torn line, bind-not-edit, audit drift, and the Agent's
      `note_commit` binding; five new gate tests in `tests/test_factory.py::EvidenceGateTests` — an
      unsourced QA verdict never reaches `git`, a captured log that **vanishes between capture and
      commit** stops the release (the tamper case), exit 3 is not green, the shipped claim is bound
      to its sha; `tests/test_ui_lane.py` (9) drives the shipped `gamebuilder evidence` in a
      subprocess — including `--verify` exiting 1 — and the status row's four states.
      *Still open:* test-XML/artefact hashing beyond the single verify log (the sculta export-lane
      probe's glTF magic bytes are captured as a log, not yet as a parsed artefact), and a
      `git_note` so the ledger id survives a rewrite of history.
- [x] **M-ARCH** **A module contract before the code, reviewed by four gates, revised against evidence (P0).**
      → *verified*: `core/architecture.py` is the machine truth (`.gamebuilder/architecture.json` →
      `docs/ARCHITECTURE.md` generated from the dataclass and asserted byte-equal to the render). Every
      field must be something an instrument can fail — a `res://` module the offline scanner can find,
      a function the file really defines, a state value exactly **one** module writes, an action the
      engine can parse, a case with an oracle that ships — and anything else comes back
      `architecture-invalid` naming the field. `review()` runs four gates (`coverage` against the
      production plan, `enforceability`, `feasibility` including a dependency cycle named with both
      files in it, `failure-paths` which requires an unhappy case for every read, every signal and
      every owned value); `ready` is all four `pass`, and a gate that could not run reports
      `gate-fault` instead of agreeing. `drift()` compares the document to the bytes in both directions
      — a module the file does not define, a script nobody declared, an owner that never writes the
      value it claims, a dependency the code never uses, a boundary it crossed — and answers **unknown**
      from an unreadable project rather than "clean", with the loop's own scratch files excluded.
      `refine()` is the operator's motto: drafts bounded by `autopilot.arch_review_rounds` per call,
      the *outer* loop unbounded because every feature boundary asks again, and an unready document
      escalates through the livelock ledger's single writer of `NEEDS_OPERATOR.md` while the build
      carries on — the loop never stops for its own paperwork (rule 18). `apply_amendment()` lets the
      implementation enhance the document only against a measurement, and deleting a module costs a
      receipt. Tools: `arch_status` (read / gates / drift / amendments — offline, so in every role's
      toolkit) and the engineer-only `arch_amend`. Asserted in `tests/test_architecture_lane.py`
      (105 tests) and the role/tool parity plus role-shape gates in `tests/test_tool_scope.py`.
- [x] **M-ADR** **One decision record per code change, written before the code (P1).**
      → *verified*: `core/adr.py` is the machine truth (`.gamebuilder/adr/<id>.json`) and `docs/adr/`
      is generated from the dataclass — asserted byte-equal to `render()`, and re-rendered **after** the
      write from what is on disk, so the human page can never describe a record that failed to land.
      A record is `title` + `decision` + `affects` (globs, `res://` and subtree both accepted) with
      `created`/`decided_at`, `status` (`proposed|accepted|rejected|superseded`) and `supersedes`;
      `validate` refuses a `decision` that is a label, an empty/absolute/traversing `affects`, an
      unknown status, a `supersedes` naming nothing, and a decision agreed in the future — it never
      coerces. **The gate is the write, not a prompt**: `Agent._adr_gate` refuses `fs_write`/`fs_edit`/
      `godot_cli_scene`/`godot_cli_resource` on a code path no *accepted* record covers (`kind
      =adr-missing`, hint naming the one call) before the tool is dispatched — so the human shell meets
      it too, and an author argues the design where it is still arguable. A `proposed` record gates a
      write without licensing one (`adr-unaccepted`), a non-code path is silent, and a record the store
      could not parse answers `unknown` rather than "no ADRs exist" (rule 22's state, not a shrug).
      **A gate with no door is a wall**: a session whose toolkit lacks `adr_write` is not gated — the
      engineer holds the unlock, QA and the reviewer deny it, and the commit bar still scores the
      register either way (`safety.adr_required` is the one knob, and is a real off).
      Currency is read off the filesystem rather than a second ledger of our own write times: a decision
      dated after the file it covers is `adr-after-the-fact`, which breaches at the **AAA bar** while
      `adr-missing` blocks at **both** — the ladder is "say why", then "say it before you build", and a
      late-but-honest record is not a reason to strand working code (rule 19's unclimbable wall).
      The register is never pruned: a commit cites these records forever.
      → *tests*: `tests/test_adr_lane.py` (validation refusals, `covers()` reach, the fail-closed pair
      both directions, torn-record → unknown, coverage vs mtime, generated docs, supersede-retires,
      the agent gate incl. knob and no-door roles, both bar gates, and the import scan that keeps
      `quality.py` from opening the register itself); `tests/test_factory.py::RoleScopeTests
      ::test_the_engineer_may_edit_but_may_not_commit` drives the real flow through the real tool —
      refused, recorded, written, and `git_commit` still refused throughout. See QUEUE.md **A-2**,
      AGENTS.md rule 36.

- [ ] **M-PLAYTEST** **Deterministic bot playtests as the acceptance gate (P1).**
      Fixed seed + tick-stepped input injection + scripted playthrough + invariant assertions (score, deaths,
      collision, wave-gating), crash/ANR capture, and perf budgets expressed as tests (min fps, max frame
      time, max draw calls). Add `/proc/pressure/{memory,io,cpu}` PSI as an early-warning signal — this
      kernel exposes PSI, which is a leading indicator that `MemAvailable` alone is not.
- [ ] **M-MODELS** **Model-side reliability for long horizons (P1).**
      Byte-stable system prompt + deterministic tool ordering so vLLM's prefix cache actually hits
      (`created_cache_tokens` is already reported — currently 0); author≠reviewer critic pass; per-milestone
      budgets/deadlines; edit-churn (thrash) detector; session `--replay` for debugging.
      Concurrency ceiling is 4 (`MAX_NUM_SEQS`), which caps how far multi-agent can fan out.
- [ ] **M-ASSETPIPE** **Real content pipeline, not just primitive meshes (P1).**
      The asset lane is now **sculta** (`forma`, v0.4.6, sha256-pinned, `~/tools/sculta/forma`):
      a pure-Rust headless polyhedral engine with static musl binaries for both linux architectures
      — it replaced headless Blender, which shipped no linux-arm64 build at all. A beveled
      boolean-cut PBR prop exports to a real glTF GLB in ~2 ms at ~13 MB peak RSS, CPU-only. The
      old **lane B** (querying a *running* Blender over the official MCP bridge for live scene
      surgery) was **deleted, not ported**: sculta has no running-app mode to query, so there is no
      live-asset bridge left, and `scene_info` is gone rather than faked. Still missing for
      AAA-style output: `assimp`, `gltf-transform`/`gltfpack` (Draco),
      `ktx`/BasisU + `astcenc` (compressed textures),
      `imagemagick`, `sox`, `fluidsynth` + soundfonts, `ccache`/`ninja`/`clang` for C++ lanes,
      `renderdoccmd` (frame capture). ffmpeg, node/npm, cmake, g++, zstd are already present.
      **Not available on this host at all:** an official Linux arm64 Unity Editor — a lane nobody
      can fail is not a capability. Sculta-side gaps that stay honest: no noise-displaced terrain
      (the pipe language has no noise field; `terrain`/`rock` presets are the honest nearest solid),
      no Cycles-style bake (maps are synthesised by `core/textures.py` and bound by
      `core/glb_textures.py` instead), no FBX (the lane exports `.glb`/`.obj`/`.stl` and refuses
      `gltf`/`fbx` by name). Decimate/LOD exists natively (`decimate(ratio)`, wired to
      `tris_budget`).
- [ ] **M-AUDIO** **Audio lane (P2):** ffmpeg `loudnorm` (EBU R128), sox synth SFX, soundfont music,
      piper TTS placeholder VO, mix buses + loudness test.
- [ ] **M-ANIM** **Animation lane (P2):** video→mocap on the local GPU (BVH) → retarget → FBX;
      procedural/keyframe generation; importer rig config. *The retarget step used to be Blender's;
      with the Blender lane gone it has no owner on this box — sculta is a static polyhedral
      modeler with no animation or retarget support, so this lane stays unreachable until something
      else fills that role (recorded here rather than papered over).*
- [ ] **M-EXPORT** **Ship-it: Godot export templates are NOT installed (P1).**
      `~/.local/share/godot/export_templates/` is empty, so nothing can be built for any platform today.
      `gamebuilder init --only godot-templates` + `godot_cli.export <preset>` → Linux/Windows/Web artefacts.
- [ ] **M-NATIVE** **Native C++/Rust + web lanes (P2):** raylib/SDL3 (needs clang/ninja/ccache/cargo) and
      a Three.js/Babylon + Vitest/Playwright lane (node/npm present) — the most fully-headless-testable stack.
- [x] **M-SNAPSHOT** **Whole-project checkpoint/rollback (P1):** an agent must be able to attempt a risky
      change across hundreds of asset/script files and revert it atomically.
      **Done and verified: `GitManager.checkpoint/checkpoints/rollback` + the `git_checkpoint`,
      `git_checkpoints`, `git_rollback` tools + `gamebuilder snapshot`; 17 tests in
      `tests/test_snapshots.py` and 4 in `tests/test_ui_lane.py::SnapshotCliTests`, all against a real
      git binary (a checkpoint lane only tested against a fake is not a safety net).**
      - Scratch `GIT_INDEX_FILE` (`read-tree -m HEAD` → `add -A -- . :!.gamebuilder` → `write-tree` →
        `commit-tree`, index unlinked in `finally`) so untracked work is captured — the `git stash` gap —
        while HEAD provably does not move and the operator's index stays empty.
      - Registry `.gamebuilder/checkpoints.jsonl` (`cp-000001`, label, ts, file count, dirty flag); a torn
        trailing line is skipped without erasing history; every object is `cat-file -e` verified and a
        collected one is flagged `OBJECT GONE (gc'd) — this is no longer a way back` before you need it.
      - Refusals: unrecorded id → `unknown-checkpoint` (hint names `snapshot --list`); current state not
        saveable → `rollback-blocked` with the tree untouched; gc'd target → `checkpoint-gone` with nothing
        restored. Restores via `git read-tree -u --reset`; the pre-revert state is checkpointed first, so a
        wrong revert is undoable (tested by reverting twice and reading the file back).
      - Files created after the checkpoint survive unless `remove_new=True`; `.gamebuilder/**` is excluded
        from both snapshot material and deletion material — ledger and registry survive a `--remove-new`
        rollback (asserted).
      - `git_rollback` is `Tier.RISK` (never automatic even with full permission — asserted), and the guard
        still blocks `reset --hard` / `clean -fd` when called through this same lane (asserted).
      - Chipped on both planes: `checkpoint cp-000007 118 files`, `restored cp-000001 (3 files,
        undo cp-000002)`, `checkpoints 2/3 ⚠gc'd`, `rollback ✗ checkpoint-gone`.
      - **Wired into the loop**: `factory` takes a checkpoint before each feature (one git lane per
        feature, closed in a `finally` so no watchdog thread leaks) and `--rollback-on-fail` reverts only on
        QA's captured non-zero engine exit — an unproven feature keeps its work and prints the id for a
        manual restore. Peak session concurrency is still asserted at 1.
- [ ] **M-GITPOLICY** **Reconcile the operator's push mandate with the guard (P1).**
      The existing AGENTS.md says *"Always push the commit: `git push origin HEAD`"* and my guard blocks
      `push` outright. Decide: opt-in `safety.allow_push` (default off, per-project, audited) vs. push stays
      human. Also needed: `pull --rebase` handling for a diverged remote.
- [x] **M-MULTI** **Multi-agent roles (P2):** designer/engineer/artist/QA/reviewer roles exist and are
      capability-scoped (`core/factory.py`, `tests/test_tool_scope.py`). **Parallel workers are
      deliberately not on the roadmap:** one GB10, one device seat, `max_concurrent_sessions == 1` is an
      asserted invariant, and the 4-slot ceiling is already saturated by a single engine pass plus the
      resident server. What was worth having from this milestone was not fan-out but the opposite —
      fewer sessions, cheaper ones, no rediscovery — see M-PROCESS.
- [x] **M-GPU** **GPU admission control (P1):** RAM admission existed; GPU work (Blender Cycles bake
      + VLM frame critique + a running game) now **serialises** with inference instead of stacking on
      the GB10. `safety/gpu.py` tracks exactly two facts — completions in flight (the client reports
      its own, around every stream) and one **seat** for a heavy device pass — and the lanes that use
      the device take it: `godot_cli._run`, `blender_cli._run`, and the vision pass.
      Three properties are the feature, not the API:
      * **Every wait is bounded** (default 45 s, `GB_HOST_GPU_WAIT_S`) and ends in a *named* refusal —
        `godot:screenshot refused; GPU pass 'blender:generate' has held the seat for 12.4s` — because a
        gate that blocks forever turns one wedged sibling into a hung factory. The godot lane returns
        it as a verdict note naming the knob; blender raises `ToolError(kind=gpu-busy)`; vision
        returns `kind="gpu-busy"` and never calls the endpoint.
      * **The seat survives blindness.** No `nvidia-smi`, or a probe that explodes, costs visibility
        and never the serialisation — the seat is the point and needs no probe.
      * **Re-entry is counted, not refused**, so a lane that screenshots inside its own engine pass
        does not deadlock against itself; and release is guaranteed on the exception path, or a dead
        pass would hold the device past its funeral.
      `gamebuilder status` now answers "is it stuck, or is it waiting for the device?" with
      `seat held by blender:generate (2 wait(s))`.
      → *verified*: `tests/test_gpu.py` (14) — six real threads through the gate with **max observed
      concurrency == 1** (measured, not asserted in a comment), refusal under an in-flight completion,
      prompt bounded refusal, the seat releasing itself when inference drains, re-entry then release,
      crash-in-pass, a exploding completion probe degrading to 0 rather than hanging, lane-level
      refusals in the godot and blender lanes, and the client test that asserts the server saw a
      request the gate knew about (`inflight` observed on the wire) — without which the gate is theatre.
- [ ] **M-CI** **Headless CI job (P2):** `gamebuilder ci --milestone N`, nightly full suite, HTML report,
      artefact store.
- [ ] **M-ZERO** **Zero-config, out-of-the-box, no learning curve (P0 — this is the product).**
      After `pip install gamebuilder`, bare `gamebuilder` must immediately work in any game folder with
      **no config file, no env vars, no flags, and no reading the README**. That means:
      1. **Auto-detect the engine** — `project.godot` → the Godot lane. Never ask the user which engine
         they use; the box decides, and the box has one engine it can actually verify.
      2. **Auto-find the toolchain** — PATH + bounded home search (`~/.local/bin/godot`, `~/Godot_v*`,
         `~/**/Godot_v*_linux.arm64` at depth≤3 with a timeout), `/opt`, and the endpoint on :8888.
         Found-in-a-weird-place must just work (Godot here lives under `~/Workspace/Playground/…`).
      3. **Zero-friction defaults** — jailed writes and headless engine passes auto-approve; only truly
         dangerous things (git history, deletion, out-of-jail, egress) ever prompt. `--ask` for the strict
         operator, `--yes` for CI. Never a modal for something the watchdog already cleared.
      4. **Every failure names its own fix** — `[unavailable] blender … run: gamebuilder init --only blender`.
         No error should require reading source to resolve.
      5. **`gamebuilder init` then never think again** — installs git-lfs/xvfb/blender/godot-templates,
         writes the journal docs, and leaves the box ready for `gamebuilder` + natural-language prompting.
      Acceptance: on this node, from a fresh shell, `gamebuilder` inside `cybersnake3d/project` reaches a
      green `validate` + a milestone commit with zero configuration written by the human.

- [x] **M-GUARD-TRUTH** **Reconcile the permission defaults with what AGENTS.md claims (P1, security-relevant).**
      Was: AGENTS.md claimed *“`allow_shell` defaults to `False`”* while `SafetyConfig.allow_shell` shipped
      **`True`** — and `Guard.require_approval_for_heavy/risk` were dead fields the agent never consulted,
      so the docs described controls that did not exist. Now the model is explicit, and the operator's
      call is that a session runs **full-permission**:
      * `safety.auto_approve` defaults to **`True`** → headless engine passes (godot validate/import/test/
        screenshot, blender generate) never stall behind a `y` prompt;
      * `safety.allow_shell` ships **`True`** (the lane is on), while the `Guard` **class** still defaults
        to `False` and the deny-list applies either way;
      * RISK-tier tools are **never automatic** — the key `require_approval_for_risk` was deleted so it
        cannot be "just made configurable" later, and `Guard.needs_approval()` holds the invariant;
      * refusals are untouched: jail, watchdog admission, deny-list and the evidence gate still refuse.
      → *verified*: `tests/test_core.PermissionDefaultTests` (defaults + tier matrix + AGENTS.md must state
      the same values), `AgentLoopTests.test_heavy_pass_runs_without_an_operator`,
      `test_risk_never_runs_unattended_even_with_full_permission`; the shell banner now states the mode once
      at start instead of asking per pass (`tests/test_ui_lane` asserts it, `ShellEndToEndTests`).

> **Honest scope note (do not let the README overclaim):** AAA in 2026 is hundreds of people, licensed
> middleware and petabytes of hand-authored art. One GB10 node and an agent cannot ship AAA. What this
> plan *can* deliver is a complete, polished, small-scope game — a vertical slice — built with AAA-*technique*
> hygiene (PBR + baked maps, compressed textures, R128 audio, perf budgets, deterministic tests, provenance).
> Unity was never provable here — no official Linux **arm64** Editor exists, no fake existed in
> `tests/fakes`, and no test could fail against it — so the lane has been **removed from the product**
> (tools, caps probe, config section, role grants, prompt rules). Godot is the engine, not the default.

- [x] **M9** **Game-dev system prompt at turn zero.** The moment the shell/tools start, the injected system
      prompt must make the agent *a game developer on a DGX Spark* — not a generic coder. It must state up
      front: the Observe→Plan→Act→Verify loop, the mandatory `docs/` artefacts (GDD/STATE/ERRORS/ASSETS),
      the exact tool catalogue it has (`godot_cli.validate/test`, `blender_cli.generate`, `git_manager.commit`,
      `fs.*`, `shell`, `memory.status`), that Blender is **headless-only** (`blender -b`), that edits must be **batched** before a compile (domain reload is the cost), that the
      host has no OOM-killer, and the loop must **verify with a build/test pass before claiming success**.
      Acceptance: `gamebuilder shell` on a cold start shows a prompt where the model can name its own tools
      and the verify-before-commit rule without being told.
- [x] **M8** **`gamebuilder init` — toolchain bootstrap.** One command installs the headless dev deps the
      `doctor` probe reports missing: `git-lfs`, `xvfb`/`xvfb-run`, `godot`, `blender`, and the optional
      `godot-templates`. It is aarch64-honest, which turned out to be the whole feature:
      **blender.org publishes no linux-arm64 build at all** (every arm64 artefact in `Blender4.2` …
      `Blender5.2` is a `*-macos-arm64.dmg`), so the aarch64 lane is Ubuntu's native `blender` package
      **plus `python3-numpy`**, which the package fails to declare and `io_scene_gltf2` imports.
      Unity publishes **no** official Linux arm64 Editor, so it is not in the manifest at all
      (`toolchain.UNSUPPORTED`) — `init` will not fetch a binary it cannot verify, and the audit no
      longer tells you to run a command that would do nothing. Default `--dry-run`; no silent `sudo`;
      SHA256/magic-byte/ELF-arch checks on every download; each dep re-probed **by running it**
      (blender's check is the `GB_EXPORT_LANE_OK` token, because `blender -b --python-expr` exits 0
      even when the script raised).
      → *verified*: `tests/test_toolchain.py` (46 tests) with the transport, the apt runner and the
      release index injected — DNS blip then success, permanent 404 costing exactly one attempt,
      truncated/error-page/SHA mismatches refused, the macOS-arm64 index that must **not** yield a
      download, an x86-64 tarball refused on an arm64 host, apt's refresh-then-`--fix-missing` ladder,
      and `tests/fakes/blender` (now also serving `--python-expr`, with
      `GB_FAKE_BLENDER_NO_NUMPY=1` to reproduce the distro's silent export failure).
      On this box: `make install` installed `git-lfs/3.4.1 (linux arm64)` and reported
      `blender 4.0.2` + `godot 4.7.2.stable.official.ed1daf0bf` with no FAILED lines; a real
      `blender -b -P templates/blender/generate_mesh.py` wrote a 2948-byte GLB (`glTF` magic).
- [x] **M-INSTALL** **`make install` must leave the box able to build a game, not just able to run `gamebuilder` (P1).**
      Was: `make install` built the venv, installed the wheel, linked `~/.local/bin/gamebuilder` — and
      stopped, so a fresh box had a shell whose first engine pass died on `[unavailable] godot`. The
      bootstrap already existed in `cmd_init` + `DEPS`; nothing called it.
      Now `install: $(EXE) check-link link bootstrap verify` — the `bootstrap` step runs
      `python -m gamebuilder.install --only $(TOOLCHAIN)` (plan) then `--apply`, defaulting
      to `godot,git-lfs,xvfb,blender`; `TOOLCHAIN=` chooses, `SKIP_TOOLCHAIN=1` keeps the old offline/CI
      behaviour, a failed download never aborts the install, and `godot-templates` (1.2 GiB) stays
      explicitly opt-in instead of being silently fetched.
      `scripts/verify_install.py` gained `audit_toolchain()`: engines are reported **by version**, a
      missing *required* engine (godot) fails the audit with the exact fix command, recommended lanes are
      notes, and `GB_ENGINE_OPTIONAL=1` (set automatically when `SKIP_TOOLCHAIN=1`) downgrades the engine
      for airgapped CI. No silent sudo, no network needed for the suite.
      → *verified*: `tests/test_install_audit.py` (12 tests) drives the audit with an engine that is
      deliberately absent — the only way to test an audit whose job is to fail there — and asserts the
      Makefile wiring with `make -n` (bootstrap chained, audit runs *after* it, nothing downloads under
      `SKIP_TOOLCHAIN=1`, `TOOLCHAIN=` override honoured, help documents the switches).
      On this box `make verify` now prints `godot 4.7.2.stable.official.ed1daf0bf` and names
      `gamebuilder init --only git-lfs` / `… --only blender` instead of passing silently.
- [x] **M-INSTALL-2** **`make install` survives a network that is briefly not there (P1).**
      Was: a Wi-Fi/DHCP blip took systemd-resolved's uplink with it mid-install; `apt-get` died on
      `Temporary failure resolving 'esm.ubuntu.com'`, the blender download died on `URLError`, and
      `make install` still printed `ok: isolated prefix` with git-lfs and blender permanently gone.
      Now `gamebuilder/toolchain.py` owns the failure taxonomy (`dns`/`refused`/`timeout`/`tls`/
      `http`/`size`/`arch`/`sudo`/`exec`) and the retry ladder — transient faults retried with backoff,
      permanent ones costing a single attempt; `apt-get update` refreshed before giving up and
      `--fix-missing` as the last rung; downloads written to `.part`, size-, magic- and SHA256-checked,
      completed archives cached under `~/.cache/gamebuilder/downloads` so a re-run resumes; the ELF
      header of every payload checked against `uname -m`; and the mirrors probed (`init --net-check`)
      *before* the sudo prompt, with the resolver named in the hint. Exit codes: 0 all verified,
      1 something still missing, 3 the network was the problem. Makefile gained `RETRIES=n`,
      `TOOLCHAIN_STRICT=1` (recommended lanes become failures, wired to `GB_TOOLCHAIN_STRICT` in the
      audit) and `make toolchain`, which does **not** swallow the exit code — that is the resume path.
      → *verified*: same 46 tests in `tests/test_toolchain.py` (`DownloadTests`, `RetryTests`,
      `AptTests`, `MakefileBootstrapTests`), plus the cache-resume and truncation cases. Caught two
      of its own bugs while being written: the test fake's non-advancing `read()` looped and wrote
      1 TB of `.part` to disk, and `_looks_like_archive` was checking `….part`'s extension.

- [x] **M-PROCESS** **The factory is scheduled, not just run: read once, remember, and bill (P0 — the
      product is an unattended team, and it was paying five times for the same facts).**
      A feature used to cost five amnesiac sessions, each spending its first calls re-asking the
      filesystem the same questions (`docs/STATE.md`, `git log`, "what scenes exist", "what is in the
      input map"), each willing to queue GPU passes for what a file read already knew, and each
      forgetting the lesson the moment its transcript was deleted. Three lanes close that, and every
      one is a *cost* governor — none of them can loosen a gate, and all four are opt-out on the CLI
      (`--no-shared-brief`, `--no-precheck`, `--no-lessons`, `--no-cost-ledger`).
      **Read once, brief five times** (`core/blackboard.py`): the supervisor reads the project
      *offline* per feature — `godot_project.scan_project`, `docs/STATE.md`, the commit list read
      while the release lane is already open, the ledger, the last evidence record, and the gates
      `QualityBar.demands()` will score this feature on — and hands the **same bytes** to every role,
      cache-keyed on a content fingerprint so the engineer's own edits move the key and a rework round
      re-reads. What it could not read is named in `MISSING` (and the role is told to go read it): a
      silently omitted fact reads exactly like a false one. The block is fenced as data that grants
      nothing, and tool names the reading role does not hold are scrubbed out of it.
      **Cheapest oracle first** (`_precheck_before_qa` + `_structural_blockers`): before QA may take
      the device seat, the engine-free scan runs. A missing `[ext_resource]` target is the case it
      exists for — `$GODOT --headless --quit` exits 0 on it — so paying five engine passes to learn
      what a file read knew was the most expensive way to be informed. The gate may buy a **named
      repair pass** (the engineer is handed the exact `file:line` and the hint, bounded by
      `autopilot.repair_passes_per_feature`) and may **refuse a commit**; it may do nothing else. QA
      still runs in the same round, and with no `project.godot` the gate does not fire, because "there
      is no project yet" is not "the project is broken".
      **Convene from data** (`role_skips`, `_review_is_wasted`): the designer stays out when the spec
      is machine-complete (≥1 criterion, a verify command named, real detail, a look target on disk
      for anything visual); the reviewer stays out only when QA's *captured* record exited non-zero or
      holds failing tests, since a review can only add a refusal the bar is already making. Prose
      never skips anybody — a red sentence over a green capture still convenes the review — and a QA
      that captured nothing skips nobody, because that path is a fail-open in optimisation's clothes.
      **Remember, and bill** (`core/lessons.py`, `core/metrics.py`): `.gamebuilder/lessons.json` keeps
      what the *machine* said when a feature fell over (captured exits, named breaches, acceptance
      defects, scope refusals), aggregates repeats, bounds itself, survives a torn file as `.corrupt`,
      and retrieves the few lines relevant to one role's tools into that role's brief — fenced,
      scrubbed, and unable to move `Agent.allow_only` any more than an asset listing can.
      `.gamebuilder/run_metrics.jsonl` bills each role (turns, calls, and how many of them were
      *reads* — the only number that says whether the shared brief earned its keep) and each feature
      (who ran, who was skipped and why, the captured exit, the scorecard, the frame numbers);
      `gamebuilder status` prints a `team` row and a run closes with a cost block, both read-only.
      → *verified*: 41 new tests in `tests/test_process_lane.py` over a **real** fixture project (the
      scanner is the gate's oracle, so it is not stubbed): the same bytes for two roles modulo a
      withheld name, absence named rather than invented, a broken `.tscn` buying a named repair pass
      instead of a GPU pass, the gate refusing a commit that a green-looking QA verdict would have
      shipped, its repair budget bounded, its `--no-precheck` switch restoring the old behaviour, the
      reviewer not convened on a captured exit 3 and *still* convened on a green capture and on no
      capture at all, the designer spared on a complete spec with QA still made to answer every
      criterion, lessons reaching the right role's brief without widening its toolkit, and an
      unwritable cost ledger costing no feature. 976 tests green offline.
      **Then it was run for real**, twice, against the local endpoint on this box (a neon-snake seed,
      `--features 1`, the real 4.7.2 arm64 binary), and the live lane — which is the only place the
      cost ledger's own numbers can be believed — reported the shape the fakes could not: 142 tool
      calls of which 105 were *reads*, and a reviewer whose headline evidence was empty. Two defects
      came out of that, each now asserted where it lives rather than in the new file:
      (a) **a red verdict with no text is not a verdict** — `godot_cli_validate` put its diagnostics in
      `content` and left `error` empty, so the model was handed `[godot-validate] ` and nothing else,
      repeated the call verbatim, and the breaker halted QA for "the same error twice" where neither
      fingerprint had any content; `ToolResult.failure` now reads `error` **or** `content`, and the
      breaker hashes the same string, so two different diagnoses are not one "same error"
      (`tests/test_core.py FailureVisibilityTests`); and (b) **`git diff` had never shown a new file**
      — index vs worktree, so an all-untracked project read as "no code changes were made" and the
      reviewer blocked a feature that had just created the whole game; it now lists untracked files
      individually (`-uall`, minus the loop's own bookkeeping and the engine cache), which is what the
      reviewer's own note asked for (`tests/test_snapshots.py DiffEvidenceTests`). A third, smaller
      one: a `SafetyViolation` was landing in the registry's crash branch, printing a Python traceback
      for the sandbox working correctly and telling the model to "try a different approach" — refusals
      now come back `kind=refused` with the reason as the instruction.
      *Still open, honestly:* the perf **trend** is a flag note rather than a gate — fps through
      llvmpipe has no measured noise floor on this box, and a gate on an uncharacterised measurement
      gets switched off after it refuses good work; the prefix-cache win from byte-stable briefs is
      asserted structurally (identical bytes, stable key) but the endpoint's actual cache-hit rate is
      not yet measured; and "how many sessions did scheduling actually save?" is answerable per run
      from `run_metrics.jsonl`, not yet A/B'd across a long unattended build.
- [~] **M-SCHEDULER** **Scheduling by *claim* instead of by role (P1).** One shipped run settled the
      question: five role sessions per feature is an expensive metaphor on a box whose GPU is 94 %
      busy with resident weights — it spent **303 of 338 tool calls on reads** and shipped nothing,
      because the reviewer and QA paid to rediscover facts the supervisor already held. Work is now
      modelled as **gaps** — propositions about the game, each with exactly one oracle that can close
      it and a cost to ask — and the scheduler's whole decision reduces to *settle the cheapest open
      question the box can afford, and never ask an already-asked question*.
      *`core/gaps.py`* — the ledger (`open/settle/block/retire`, an append-only receipts plane,
      `refuse_repeat` backed by the receipt that says what the first ask learned).
      *`core/objective.py`* — a measured `GameIndex` (every fact read out of artefacts already on
      disk, absence staying **unknown** rather than becoming zero), the seven-rung `Spine` that is
      the 24-hour definition of "there is a game", and the `ObjectiveBook` whose `raise_targets` is
      the answer to "what happens when every target is met" — derive the next tier, refuse anything
      no probe can measure with `[target-invalid]` naming the metric.
      *`core/broker.py`* — the loop: prover first, ladder after, quarantine as a per-feature outcome
      rather than a halt, bounded waits, and a park that is announced instead of an exit.
      *`core/budget.py` / `core/learn.py` / `gamebuilder/host/`* — the token ration (read from the
      box's own measured tok/s, or admitted as an assumption), the pass that derives new gaps from
      what was just measured, and `SparkPlan`, which answers *may I start something* from
      `nvidia-smi`/`/proc` at the moment of the decision and refuses in the name of the probe that
      refused (`MemAvailable`, `PSI`, `temperature.gpu`, `seat`, `completions-inflight`).
      Three read-only screens: `gamebuilder gaps`, `gamebuilder objective`, `gamebuilder host`.
      → *verified*: **189 new tests** — 163 across `tests/test_gap_lane.py` (29),
      `test_objective_lane.py` (34), `test_broker_lane.py` (29), `test_learn_lane.py` (20),
      `test_budget_lane.py` (22), `test_host_lane.py` (29) — plus
      `tests/test_llm.py` +12 and `tests/test_core.py` +2 (the truncated-payload pair, and the
      generated-docs `git add -A` gate), `tests/test_ui_lane.py::SchedulerCliTests` +10 and `tests/test_install_audit.py` +2; **1165 green** offline. The tests were written to catch
      the module, not to bless it, and they caught thirteen things: a free `offline-scan` **certifying
      a gap whose prover was `engine-verify`** (now `wrong-oracle` — the cheap oracle may report and
      emit work, never sign it); an oracle that reported **failure** still settling its own gap
      because `settle` ignored `res.ok` (a `FAILED` godot pass leaves a log file, and the file's
      existence is not the verdict); `retire` sitting *inside* the escalation ladder, so a feature was
      quarantined as "investigated" while `author` and `engine-verify` had never been asked — the
      endpoint being briefly down is not an investigation; an unwired oracle **blocking** the gap for
      the rest of the night instead of being receipted and stepped past; **`--steps` not bounding a
      parked or permanently-waiting run** (asserted: the first draft spun until the harness killed
      it); `budget.spend(kind=…)` raising a `TypeError` into its own bare `except`, so the day's
      inference ration **never moved** and every allowance was a story; `Ration.day_started` stamped
      from wall-clock `time.time()`, which made the day-rollover branch unreachable under any
      injected clock; `structural_errors` reading **0 when no scan had ever run** (a clean bill of
      health from nobody), and the spine's "the player can play" rung measured by the *script count*,
      so one `main.gd` and no `[input]` section climbed it — both are spine gates, i.e. both were a
      way for a broken game to look finished, and `input_actions` now comes from the parsed
      `[input]` section; `calibration()` taking a directory literally and then failing its own
      `save()`, leaving a box permanently uncalibrated while every estimate quietly said *unknown*;
      `HostProbe.state` raising out of a `/proc` read (a probe may be blind, it may not be fatal);
      `pyproject`'s explicit package list omitting `gamebuilder.host`, i.e. an installed wheel
      raising `ModuleNotFoundError` for a lane every checkout-side test had just passed; and the
      truncated-tool-call pair — a cut-off payload stored as the assistant's own turn was **replayed
      to the endpoint, which answered `400 Unterminated string` and killed the session having written
      nothing** (`to_wire` now repairs for the wire while the tool call stays refused), and the
      refusal's hint — the one part naming the keys the model had been reaching for — was dropped
      before it reached the transcript.
      *Wired now (2026-11-24):* **four oracles meet their real lanes** —
      `core/broker_lanes.py` + `gamebuilder gaps work --steps N [--oracle …]`: `offline-scan`
      (`godot_project.scan_project`), `measure` (the same index `objective` prints), `asset-audit`
      (`core/assets`, numbers out of the files) and `engine-verify` (a real
      `godot_cli_validate`, taken through the harness registry so the guard, the capability probe,
      the jail, the memory admission and the one GPU seat are the ones the agent gets). Each writes
      its capture under its oracle's own artefact directory or answers `unknown`: a project with no
      `project.godot` blocks the gap with a reason instead of graduating clean, and a broken scene
      is worked into child claims rather than settled by the file read that found it. Asserted in
      `tests/test_broker_executors.py`, engine included — the skipped-if-no-binary half re-hashes the
      real 4.7.2 validate log as the evidence the ledger accepts.

      *Still open, honestly:* the **session-class oracles stay unwired** — `author`, `judge`,
      `vendor-decide`, `frame-review`, `lighting-readback`, `playtest`, `library-pull` have no
      executor, and `gaps work --oracle judge` exits 2 naming the gap in `WIRED` rather than
      pretending; wiring `author` means the role/tool-scope rules, not just a call. `gamebuilder
      factory` remains the product and the team pipeline. The 24-hour pace (`Pace.behind`) is
      asserted with measured estimates but never validated against a real day; the learning pass has
      not been fed by a live run (its `Facts` are constructed in tests); and `judge` /
      `vendor-decide` have no schema-bound call behind them yet.

## Since the one-command cutover (unverified on purpose — these are gaps, not work-in-progress)

- [ ] **The scheduler's `work` door has no operator.** `gamebuilder gaps work` used to be the only
      command that ran the broker's wired oracles (`offline-scan`, `measure`, `asset-audit`,
      `engine-verify`). It is `core/broker_lanes.work()` now: the loop calls it, a human cannot. The
      claim queue therefore advances only when the loop decides to, and `gamebuilder objective` /
      `gamebuilder gaps` / `gamebuilder host` are gone with it, so an operator reading the queue has
      no instrument for *why* a claim is open. Fix is one flag on the one command (something like
      `--work-claims N`, running the lane under the same seat/admission/guard rules), not a new verb —
      and it needs the tests that `tests/test_broker_lane.py` (rules) cannot give it.
      *Verified when*: a test drives `autodiscovery` and shows a claim closing through a real oracle,
      with the artefact path checked by the ledger and the day's ration moved.
- [x] **`gamebuilder/ui/` deleted** (console, cockpit, web read model, guided wizard, REPL, status
      board) together with `tests/test_ui_console.py`, `test_ui_web.py`, and the UI half of
      `test_ui_lane.py`. What the screens genuinely *did* — narration, liveness, the cost block — is
      asserted in `tests/test_cli_lane.py`, `tests/test_activity_lane.py`, `tests/test_runlog.py`,
      `tests/test_input_lane.py` and `tests/test_session_lane.py`.
      → *verified*: `make test` green, and `tests/test_cli_surface.py` proves no removed verb can be
      reached and that a bare invocation writes nothing it reports on.

## The escape ladder (`core/stuck.py`) — what is proven, and what is not yet

The 2026-11-28 `snake` run is the reason this exists: 88 minutes, 150 turns, 190 engine boots, **zero
features shipped and no crash** — the loop stopped itself on a streak while a named blocker
(`application/run/main_scene` points at a scene that does not exist) went unowned on every feature.
The ladder and the "only a human stops it" policy are asserted in `tests/test_stuck.py`,
`tests/test_autopilot.py` and `tests/test_factory.py`, and mutation-checked (put the give-up rule back
and the escalation test fails; neuter the ladder and both escalation tests fail). What is *not* proven:

- [ ] **Nobody has watched it rescue a real build.** Every assertion runs against the doubles in
      `tests/doubles.py`, which prove the *policy* and nothing about whether a repair feature actually
      unblocks a stuck project. The snake run is still sitting in `~/Workspace/snake` — the same brief,
      restarted, is the test.
      → *verified when*: a real run reaches ≥1 committed feature, and `run_metrics.jsonl` shows a
      `{"ev":"stuck","move":"repair"}` line whose feature then closes the `missing-main-scene` claim.
- [ ] **`breakout` might mean "try the same thing, louder".** The rung forbids re-running the identical
      brief and demands something *materially* different, but "materially" is the model's word, not a
      measurement. The honest instrument already exists — role/tool/read counts per feature in the cost
      ledger — so a breakout that repeats the failed attempt's tool shape is detectable.
      → *verified when*: the ledger can answer "did the breakout change anything?" and a breakout whose
      tool-call fingerprint matches the failed attempt at ≥90% is counted as the same failure.
- [x] **A genuinely dead box now waits — and keeps the queue alive.** A memory dip on a box shared with
      the inference server is weather, not a reason to lose a two-hour run; the wait is bounded per cycle
      with a floor so it can never hot-poll (`stuck_rest_s`/`stuck_rest_cap_s`, `min 1s/2s`). The
      "backlog exhausted" exit is gone: `core/generate.py` produces work from the offline scan, and
      `Roadmap.revive` buys retired features back with a receipt. Still open: a box that is *permanently*
      below the floor runs until `--minutes` or Ctrl-C with no loud "unusable for N minutes" signal — a
      feed line and a log level, not a stop.
      → *verified when*: a permanently-hostile probe shows the run alive at the budget, every wait named,
      and one escalating `host has been unusable for …` line instead of silent repetition.
- [ ] **The idea machine has only ever been read, never watched.** `propose()` produced the right items
      against the real stuck project (main scene, zero tests, feel, pause, save, HUD, key light, 2 orphans)
      and the finished-fixture test proves it stays silent when nothing is missing — but nobody has seen
      whether a day of produced features is *progress* or churn.
      → *verified when*: a 24-hour run's cost ledger shows produced (`origin=robot`/`insight`) features
      closing at the same rate as planned ones, and no produced item appears twice.
- [ ] **Knowledge sessions are graded on the file existing, not on the answer being right.**
      `core/insights.py` turns "the engine said `add_segment` does not exist" into a `Find out:` feature
      whose deliverable is `.gamebuilder/knowledge/<topic>.json` written from `godot_cli_eval`'s own
      output — the instrument, not the model's memory. What is *not* checked is whether the recorded
      answer matches what the instrument printed; a session could paraphrase. Nothing may read those
      files as truth yet.
      → *verified when*: the knowledge artefact carries the instrument's raw output (hash or captured
      line) and a gate refuses a file whose answer is not traceable to a run in the same feature.
- [ ] **Insights are harvested but not yet taught.** The store is read by nobody but the backlog lane;
      `core/lessons.py` still owns what reaches a brief. Two memories, one voice — fold or cross-link
      before either grows a second consumer.
- [ ] **The repairs are a table, not a mind.** `REPAIRS` covers the blockers that have actually been
      observed. Anything else falls through to `decompose`/`rotate`, which is better than stopping but
      will not fix an unfamiliar problem; the register grows from real `{"ev":"stuck"}` lines, never from
      guesses about errors nobody has seen.

## Observed on the live 2026-11-30 run (what the doubles could not tell us)

`autodiscovery "make a 3D neon snake…"` against the real stuck `~/Workspace/snake`, 3 features / 45 minutes,
working tree via `PYTHONPATH` (the console script was then still a **Nov-28 installed copy**; `make install`
has since reinstalled it from this tree — the hazard stands, and `scripts/verify_install.py` is what reports
the copy an operator is actually running). What the run showed, and what is now fixed and asserted:

- the pre-QA repair pass read the project for 7 minutes and wrote nothing (now judged by its calls, tasked,
  and clock-bounded);
- every role burned a call opening `docs/STATE.md`, which has never existed (now an `ABSENT` block);
- a role mis-called `docs_read` repeatedly and was halted for it (the refusal now teaches the call, and is
  counted as a decision);
- the insight lane fired twice for real — `Find out: engine api used by reviewer` / `…used by qa` — from
  sessions with 27 and 24 calls dominated by `godot_cli_inspect`/`godot_cli_eval` probes.

## Observed on the 2026-11-30 install lane (the wheel was fine; the box had no engine)

`make install` printed `gamebuilder: no such command: 'init'` three times, installed **no toolchain**, and
still ended `ok: isolated prefix, all modules import`. The bootstrap had been orphaned by the one-command
cutover: `cmd_init` was deleted, `make install` kept calling it, and nobody had ever run the target after
the deletion. Fixed and asserted:

- the bootstrap is a module door the Makefile owns (`gamebuilder/install.py`, `python -m gamebuilder.install`)
  so `make install` / `make toolchain` / `make doctor` work while the product keeps **one** subcommand;
  `tests/test_installer.py` pins plan-does-nothing, the 0/1/3 exit contract and "not a product verb", and
  `MakefileBootstrapTests` (both audit files) pins the recipes against `make -n`;
- **a hint may not name a command that does not exist** (`HintHonestyTests`): the cutover left 12 live
  model-facing strings telling the agent to run `gamebuilder init|snapshot|steer|shell|autopilot`, each of
  which costs a turn and teaches the model that this harness lies about its own toolbox. Two tiers — a
  deleted verb anywhere in a said string, and an invented verb in an actionable context — both
  mutation-checked;
- the **Unity lane is removed** rather than deferred: `tools/unity_cli.py`, `tools/unity_log.py`, the `caps`
  probe and `unity`/`unity-mcp` rows, the config section and its four aliases, the guard's `-batchmode`/
  `-nographics` policy, the role grants, the prompt rules, the LFS/gitignore entries and the audit row are
  gone. It could not be installed, faked or failed on this box, which is the same claim the register
  refuses elsewhere. `toolchain.UNSUPPORTED` stays as the place a lane is *retired*; `xvfb_path` moved to
  `GodotConfig`, where its only reader lives.
- `make doctor` is a measured plan again (the target used to call `-m gamebuilder doctor` and print the
  usage error in colour), and every lane row — including `asset-library` — now prints the door that works.

Still open:

- [ ] **Nobody has landed `scenes/main.tscn`.** Four sessions were told the setting points at a file that
      does not exist and the hint names the two fixes (`godot_cli_project_setting` — `scenes/arena.tscn` is
      right there — or `godot_cli_scene`). Strict-task repair passes should close it; if the next live run
      still does not, the hint is not the problem and the repair lane needs a tool-level look.
      → *verified when*: the run's evidence ledger holds a `godot_cli_smoke` pass whose main scene resolves,
      and `run_metrics.jsonl` shows the structural claim go from error to clean between features.
- [ ] **`godot_cli_eval` refused a QA snippet** (`var out: Dictionary = {} … out["main_scene_exists"] =
      ResourceLoader…`, reported as `[godot-eval] ran: …` and `ok=False`). What the log gives is the echoed
      snippet, not the engine's own line, so the *cause is unproven* — my read is that top-level `var`
      declarations are the problem, and `build_eval_source` already splits `top_level` out, so it is a
      wrapper question rather than a model question. Noted as a knowledge item by the insight lane either
      way, which is the wrong answer: the loop should stop harvesting the same confusion as a discovery.
      → *verified when*: a snippet with top-level `var` declarations is run on this box, the refusal (or
      success) is reproduced in a test, and if it is the wrapper, the fix is there — not in the knowledge
      store.
- [ ] **A role session reads ~60–100% of its calls.** The blackboard removed the worst of it; the remaining
      reads (`fs_read×13`, `godot_cli_inspect×4` per session) are the next thing worth measuring, not the
      tokens — the reads are what make a 5-minute session out of a 30-second fix.

## Observed on the live 2026-12-01 run (26 hours, 26 features, zero commits)

`autodiscovery "make a 3D neon snake: 60fps, grid-locked AI food spawning, game-over screen"` against a fresh
`~/Workspace/snake`. 26 features, ~40M tokens, several hundred engine boots, **no commit and no traceback** —
nothing crashed, which is exactly why nothing was caught. Every feature died on the reviewer's own sentence:
*"the diff contains only build artifacts and metadata, I cannot verify the implementation"*. It was right.

Fixed and asserted:

- **the reviewer's evidence was a file listing, not a diff** (`tools/git_manager.diff`). Unborn HEAD ⇒ empty
  `git diff` ⇒ untracked paths listed in git's alphabetical order and cut at 60; `GodotProject/.gamebuilder/`
  (116–2476 verdict/log files) sorted before `GodotProject/scripts/`, so the loop's receipts *were* the whole
  diff. Now: real content hunks, bookkeeping filtered by path component **at any depth**, ranked by
  `evidence_rank` so code is never the truncated part, every omission named with the call that lifts it.
  Two silent failures fell out of the same hole: the bar's `no-unfinished-markers` gate could not see
  brand-new code, and `changed_code` was permanently 0 on a new project.
  → `tests/test_snapshots.py::UnbornDiffEvidenceTests` (6 tests, incl. 200 verdict files that must not bury
  one `.gd`).
- **the loop re-bought an answer it already had** (`core/livelock.py`). The per-session breaker cannot see a
  cross-session repetition, so a reviewer that refused these exact bytes was convened again and again at
  ~250k tokens a visit. Replaying the run's own 44 reviewer sessions from `run_metrics.jsonl` through the
  ledger: it fires at the **3rd** (inside the first feature) and declines to bill **6,577,457 of the
  10,387,868 reviewer tokens** the run spent — 63% of the most expensive opinion in the loop, on one run. Now: shared verdict ledger, wait-for-graph deadlock detection, a fixed-point rule for
  measurement lanes, and a persisted note for the human. Borrows shared-scope circuit breaking (Hystrix),
  wait-for-graph deadlock detection (Coffman/Dijkstra), CrashLoopBackOff's persisted reason (Kubernetes) and
  the build cache's up-to-date check (Gradle / LLVM's pass fixed point).
  → `tests/test_livelock_lane.py` (21 tests; `test_a_skipped_reviewer_leaves_its_refusal_in_place` is
  mutation-checked — deleting the `review withheld` branch makes a commit appear and the suite fail).
- **one red assertion, unassigned, taxed all 26 features** (`core/insights.py`, `stuck.REPAIRS`). The ladder
  could staff "no tests" but not "this test". `godot_cli_test: total=3 passed=2 failed=1` sat in every capture
  for a day; nobody was ever given it. Now the capture staffs it by name, and `failed=0` staffs nothing.
  → `tests/test_insights.py::test_a_test_that_stays_red_becomes_assigned_work`,
  `tests/test_stuck.py::test_a_test_that_will_not_go_green_gets_somebody_assigned`.
- **`get_tree()` in an eval snippet halted sessions** — five times, one fingerprint, on the gotcha AGENTS.md
  already records (`extends SceneTree` *is* the tree). The template now serves the idiom, and
  `GodotCLI._eval_hint` teaches what it cannot absorb.
  → `tests/test_godot_project.py::EvalLessonTests` (offline) +
  `tests/test_godot_lane.py::TemplateParseTests::test_get_tree_works_in_an_eval_snippet` (real 4.7.2 binary).

Still open, kept honest:

- [ ] **the game on disk is still not playable, and the harness has been saying exactly why since the first
      hour.** The user's report — "a light blue screen and `score` in the corner" — is
      `tests/test_boot.gd::test_scene_has_content: expected true: **blockout food present**`, which has failed
      in every one of the 26 features: `scripts/main.gd::_ready()` builds the floor, the arena, the snake and
      the HUD but never calls its own `_build_blockout()`, so no food is ever instanced; the sky dominates the
      frame and the only visible authored thing is the score label. Vision refused every frame for the same
      reason (`Snake not visible`, `Food not visible`) and the playtest lane failed (`failed=1`) — three
      instruments agreeing, **nobody assigned**. That is the gap the `failing-test` repair rung closes: the
      fix is one line of game code, and it is now staffed work rather than a nightly refrain. A play-first
      spine (a moving, visible snake before materials and UI) is the follow-on.
- [ ] **the deadlock detector needs both ends stuck to fire.** Nothing writes a `release` verdict today:
      `livelock.deadlock()` only closes a cycle once the release lane is *seen* blocked. Record the commit
      refusal (`commit-refused: no review`) as a verdict and the cycle names itself one feature earlier.
- [ ] **`reviewer` is the only lane wired into the ledger.** A QA that repeats an identical refusal, or a
      quality bar that breaches on the same bytes nightly, is counted but not yet acted on — convene
      `note_verdict` from those lanes and let `_escalate` decide by owner.
- [ ] **no quarantine register yet.** The failing test is staffed as p0 work, which is the honest half; the
  unowned-test UI (`quarantine.json` with an owner and a review-by date, never a silent pass) is not built.
- [ ] **the thresholds are unvalidated guesses.** `stall_after_verdicts=3` and `stall_after_attempts=2` are
      reasoned (once is a review, twice is a pattern, three identical verdicts is a door that does not open),
      not measured against a fleet of runs. Both are `GB_AUTOPILOT_*` knobs; neither can make anything pass.
- [ ] **the 26-hour run's project was not rescued.** `roadmap.json` has 26 features retired at their attempt
      ceiling; `Roadmap.revive` buys attempts back, and none of this has been re-run end-to-end against the
      live endpoint (`tests/test_livelock_lane.py` uses the fake team — the supervisor's discipline is what is
      under test, and the real proof is a shipped sha).

### Two bugs from the operator's own run (2026-12-01, 10:40)

- [x] **the design phase had never once asked the model.** `core/production.py` called
      `complete(model=…)`; `LLMClient.complete` has no such parameter, so every real run died with a
      TypeError caught by the broad `except` and printed as a calm `refused:` line, then built to the
      enforceable default. The suite stayed green because the test stub took `**kw`. Fixed, and the
      fake is now a contract (binds against `inspect.signature`); `ClientCallSignatureDriftTests` casts
      the same net over every shipped call into the client and `Agent.run` — the `Agent.run(on_event=…)`
      bug in this file's own history is the same class.
- [x] **the log printed over the steer prompt.** `steer› [10:40:42] backlog: 10 open features` — the
      clear-before-commit was gated on `_live`, which only turns on when a role starts, and the prompt
      never came back because an empty buffer was read as "the lane wants nothing". See rule 4 of the
      one-command section; `PromptOwnershipTests` holds it, including the shipped pair on one stdout.
- [ ] **the run still needs its first shipped sha on the real endpoint.** Everything above is unit- and
      transcript-tested; `tests/test_livelock_lane.py` runs the fake team. The proof that matters for
      `~/Workspace/snake` is a commit sha plus QA's captured verdict from a live run — with the
      `blockout food present` assertion red until somebody staffs it (now: the `failing-test` rung).

### Debugging the box (the same run, second bug class)

The failure was not only that the loop repeated itself; it was that **nothing in the run could tell
a person what it had seen**. The one line that explained 26 hours — `FAIL
tests/test_boot.gd::test_scene_has_content: expected true: blockout food present` — was cut out of
the terminal, the machine plane *and* the journal by a single `text[:110]`, and every
`log.debug("why we dropped it", exc_info=True)` in the package had no handler installed anywhere, so
it went to the bit bucket. Fixed in `gamebuilder/util/diag.py` (+ rule 20 in AGENTS.md, held by
`tests/test_diag_lane.py`): head+tail clipping with named drops, a line-scoring summariser for the
screen, the whole report in the journal and the JSON plane, `GB_DEBUG=1`/`GB_DIAG=1` to lift every
budget at once, `--log-level` finally wired to a real logging handler, and a bridge that puts the
swallowed exceptions and their tracebacks into the run log.

- [ ] **no post-mortem reader.** The run log is now worth reading and there is still no way to ask it
      "every red tool call in this run, with the reason" without `jq` over `.gamebuilder/runlog/*.jsonl`.
      It must not become a second subcommand (the one-command rule), so the honest options are the
      terminal the run already owns or `runlog`'s own formatter — decide, then build one.
- [ ] **the run log is bounded and rotates**, so a week-long build keeps the newest window: a
      swallowed exception from hour two can age out before anyone asks about hour 168. Retention is
      `keep_rotations`; anything older than the window needs the post-mortem reader above to have run
      *during* the run, or it is gone.
- [ ] **`GB_DEBUG` is not honoured by every lane yet.** The engine lanes cap their own diagnostics
      (`brief(max_errors=…)`, `warnings[:5]`, `failures[:12]`) and now count what they drop, but a
      debug switch that raised those caps would be more honest than a switch that only un-clips
      strings after the lane has already chosen 12 of 20 failures.

## The invariant lane (2026-12-01) — what is proven, and the hole that remains

Proven by `tests/test_spec_lane.py` (56 tests) and `tests/test_spec_engine.py` (real 4.7.2 arm64
boots): the closed vocabulary refuses an unmeasurable rule by name; `unevidenced` never reads as a
pass; the seeded play really presses the project's own mapped actions (an unmapped action exits 5);
a falsification carries a shrunk repro that reproduces; the commit veto, the staffed priority-0 fix,
the per-set repair budget and the supervisor's own boot (billed by the seat, unknown when the seat
will not answer) all behave.

- [x] **The recorder is model-authored, so a rule can be satisfied by theatre** — *half closed
      2026-12-01 by the harness's own sampler; the remaining half is named below.* `GBSpec.report("score",
      score)` used to be the only channel: a game that reported a constant `score` passed `monotonic`
      while being broken. `templates/godot/gb_spec.gd` now also samples the live tree itself
      (`observed`, keyed `Arena/Snake.score`), both harnesses call it per sampled frame, and
      `core/counterfactual.py` prefers that reading, refuses the pair when the two disagree, and stamps
      `observable_via` on every verdict (`core/quality.py` gates on it, `chips.py` and `docs/MODEL.md`
      say it). `nodes_exist`, `input_mapped` and `event_after_input` were already safe.
      **Closed the same day** for the scalar kinds: `godot_cli_spec` hands the judge each trial's
      `observed` bag, `core/invariants.py` reads it through the *same* matcher the causal judge uses
      (`counterfactual.observed_series`/`conflicts`), and `rules-observed` refuses an `aaa` commit whose
      rules passed with the transcript as their only witness. What is left open is the **sequence** half —
      `distinct_members` and `guarded_transition` take their subjects from `report_list`/`report_state`,
      which a scalar-only sampler cannot reach, so those two still rest on the author's word and carry an
      empty `via` (*unknown*, neither credited nor accused). See the item below the instrument-half
      section, which names the bound a sequence channel needs before it can be built.
- [ ] **The `slice` bar does not breach on unmeasured rules** — deliberate (slice is the honesty floor,
      and a 2D prototype with no designed rules must still ship), but it means a `--bar slice` run can
      ship unpoliced logic. Decide whether "the plan states ≥1 rule" should make `rules-measured`
      breach at `slice` too, once the reporter hole above is closed.
- [ ] **Only the main scene is played.** `godot_cli_spec` takes `scene=`, and the design's later
      milestones (pause, game-over, level complete) live in scenes the probe never boots unless a role
      asks. The playtest lane has the same limit; both need the scene list from the production plan.
- [ ] **No operator door for counterexamples** (one-command rule): the ledger is read as
      `.gamebuilder/counterexamples.jsonl` or through the run's own feed and `NEEDS_OPERATOR.md`. That
      is consistent with the deleted cockpit, but it means auditing a day of falsifications is `jq`
      work until the run's closing block grows a rules line.
- [ ] **Never proven end-to-end on a live run.** `test_spec_engine.py` boots the real engine against a
      fixture; what has not yet happened on this box is one `autodiscovery` run where the loop designed
      a rule, played the game, found a real counterexample, staffed the fix and shipped the sha that
      settles it. Until it does, the lane is asserted, not demonstrated.

### The epistemics lane (2026-12-01, second pass on the paper) — proven, and what is still thin

`tests/test_closed_loop_lane.py` (51 tests) asserts the four mechanisms the paper asks for beyond a good
instrument: pre-registration (`core/protocol.py`), `irreproducible`/`inconsistent` as knowledge states
(`CounterexampleStore.note_observations`), recalibration of settled claims (`GapLedger.recalibrate`),
and information-ranked experiment selection inside a cost tier (`Broker.gain`). Two things were learned
the hard way while wiring them, and both are now asserted rather than assumed:

* **`subject_fp` had no producer.** `GapLedger.recalibrate()` was dead code — nothing in the settle path
  ever filled `settled_fp`, so every claim was "unrecorded" and none could ever be re-opened. The test
  that appeared to cover it *hand-fed the field*, which is the exact failure this repository has been
  bitten by three times (`budget.spend`, `metrics.role`, oracle billing). `ExecResult.subject_fp` now
  carries the fingerprint from the four wired oracles through `Broker` into the ledger, and the test
  drives the broker instead of setting the attribute.
* **A quarantine with no exit is an unbounded gate.** The first draft benched an oracle permanently on a
  single contradiction. `QUARANTINE_MAX_S` / `QUARANTINE_HEALSEC` bound it, and expiry erases nothing —
  the fault stays readable in `faults()`.

Still thin, kept here rather than papered over:

- [ ] **Recalibration has never been observed firing on a real project.** It is asserted against
      executors and stub fingerprints. The first live `gaps work` run must be checked for the
      `recalibrated: N claim(s) re-opened` line; if it never appears across an afternoon of edits, the
      fingerprint comparison is wrong in a way the doubles cannot show. The failure mode to look for is
      two spellings of "the project" between producer and checker — both sides must call
      `broker_lanes.project_fingerprint`.
- [ ] **`inconsistent` covers one proposition only.** Scanner-vs-engine on unresolved `res://` is the
      pair with a real contradiction test. Other useful pairs (`measure`'s fps against the playtest
      sampler's, `offline-scan`'s test tally against QA's captured tally) are never compared, so the
      register will stay nearly empty and must not be read as "the instruments agree".
- [ ] **Nothing reconciles a contradiction.** A fault quarantines, expires and accumulates; no lane
      re-asks the two oracles under one protocol and reports which one moved. Until something does, the
      record is an operator's reading matter, not a step in the loop.
- [ ] **`gain()` is a monotone stand-in, not Bayesian design.** It uses what the ledger already records
      (open dependents in both directions, attempts so far, spine proximity). There is no posterior and
      no utility model, so "expected epistemic gain" in the README means *a tie-break that names its own
      inputs*. Going further needs a per-oracle hit-rate history, which the run does not keep yet.
- [ ] **No operator door for protocols either** (the same one-command constraint as counterexamples): the
      register is read as `.gamebuilder/protocols.jsonl`. A refused weakening is in the feed and in the
      tool's own refusal; nothing yet summarises "what we agreed to measure, and did we measure it".
- [ ] **Automation bias is unmeasured here.** The paper's own evidence is that AI help *degrades* some
      humans (mammography: expert accuracy 82% → 45.5% under misleading cues), and our reviewer/QA
      surfaces are written to be agreeable prose. No mechanism yet checks whether the operator is being
      led — e.g. showing the capture beside every claim, or refusing to summarise a verdict without its
      artefact. Start with the closing cost block: every visual claim already has to name its frame; the
      same should apply to the words.

### The recovered `snake` run (2026-12-01, afternoon) — what the instruments said

The 26-hour project was found with its `GodotProject/` gone and no commits: the only copy of the
day's work was the **checkpoint commit objects** in `.git/objects` (27 dangling commits, newest
157 files at 06:02). Recovered non-destructively with `git archive` into
`../snake-recovered`. Two facts that only instruments produced:

* `tests/test_boot.gd` had been red all night on `blockout food present` — an assertion naming
  `FoodBlockout`, a node only a **never-called** `_build_blockout()` created. The real food is
  spawned by the Arena (`FOOD_NODE_NAME = "Food"`). Fixed the test to ask the Arena what its node is
  called, deleted the dead trio (`_build_blockout`/`_accent_material`/`_food_material`), and the
  project's test tally went `2/3 → 3/3 GREEN` for the first time. A test that names a node the game
  never builds is not a check, and the loop spent hours trying to bend a working game to satisfy it.
* With the tests green and the invariant lane green on `nodes_exist`/`input_mapped`/
  `no_project_errors`, `vision_inspect` on the captured frame still said: **`blank=True`,
  severity `blocking`, "a solid blue gradient with SCORE 3 … no 3D objects, floor, snake or
  food"**. Nodes in the tree ≠ pixels on screen. This is the exact complaint the operator made, and
  it is why a screenshot may never stand in for having looked at it.

- [x] **The spec lane falsified itself once, and that was a real bug.** `gb_specrun.gd`'s own note
      ("the game reported nothing to GBSpec") was parsed as a *project error*, so
      `no_project_errors` was broken by the judge's own diary. Lane notes now carry
      `severity="warning"` and `godot_log.project_error_messages()` is the only gate on the rule
      (`HarnessNotesAreNotProjectErrorsTests`, with a fixture shaped like real 4.7.2 output — the
      parser only believes an error it can attribute to a `res://` path).
- [ ] **Why nothing renders is still open.** Measured, not explained: nodes exist, meshes are
      created, the camera is in the scene at `(0,14,10)` looking at the arena centre, yet the GL
      frame is sky + label. Candidates worth checking in order: the runtime-built meshes' world
      positions versus the camera frustum, an environment/sky that draws over the 3D budget, and
      material alpha on the floor. An `eval` probe to answer it died on its own harness
      (`await process_frame` is illegal in the generated snippet context — the lane's error message
      named the file and line correctly, which is the point of that lane).
- [ ] **The checkpoint ledger is as fragile as the project.** `.git/objects` held the work;
      `.gamebuilder/checkpoints.jsonl` (which names the recoverable ids) is inside the workspace, so
      a wipe takes both the code and the index of what could be restored. Recovery today worked only
      because `git fsck --lost-found` can enumerate dangling commits — which the loop never asks it
      to do.

## The counterfactual lane (2026-12-01, third pass on the paper) — proven, and what it still cannot say

`tests/test_counterfactual_lane.py` (72 tests) and `tests/test_counterfactual_engine.py` (10 tests, real
4.7.2 arm64 boots) assert the paper's fourth instrument: the closed vocabulary refuses a claim that
cannot fail; both arms of a claim run one seeded schedule with one variable forced; the lever is read
back by the engine, so *the gauge could not move* (`inconclusive`) is never reported as *the game failed*
(`refuted`); a fact the game never reported is `unevidenced`; the ledger settles only on a later capture;
`attribution()` answers "which variables are actually responsible" as data; the commit veto, the staffed
priority-0 fix, the per-set repair budget and `NEEDS_OPERATOR.md` all behave; the supervisor boots the
experiment itself when no role did, billed to the seat.

- [x] **The observables are still model-reported, so an explanation can be satisfied by theatre** — closed
      2026-12-01 (`AGENTS.md` rule 25). The harness now reads the live node tree itself (`observed` in
      `.gamebuilder/perturb/*.json` and `.gamebuilder/spec/*.json`, kept in its own bag so a `report()`
      call can never overwrite an instrument), the judge decides on that series when a node holds the
      name, refuses to settle a claim whose two instruments disagree, and stamps `observable_via`;
      `observable-provenance` breaches the `aaa` bar when every held claim rests on the game's own
      reports, and `observable-contradicted` refuses at both bars. Proven on the real binary in both
      directions (a project that reports `volume_db = 500` while the node holds its default; a project
      with no recorder at all whose claim still HELDS on the node's numbers).
      **What it did not buy:** the sampler reads *stored scalars off nodes*. A fact that exists only as a
      local in a function (`var c = 0; ...; score += 1` in a loop, never on a node) is still invisible to
      the instrument, so `unevidenced` remains the right answer for it and the game still has to put the
      fact somewhere a node can hold. Ranking a lever the sampler has seen above one it has not is a
      heuristic, labelled as one in the candidate's own `why`, not a probability. And the sampler's key
      spelling (`Node/Path.property`) is now part of the claim language: an observable that matches two
      nodes is refused as ambiguous rather than guessed, so the design has to name the node to be believed.
- [ ] **One lever at a time: no interaction effects.** Every claim intervenes on a single variable, which
      is the right first instrument and the wrong one for a coupling — a lever that only matters while
      another is set a particular way reads `inert`, and the loop correctly reports it as decorative. What
      is missing is the paper's design-of-experiments step: a small factorial (two levers, two levels,
      shared schedule) queued as a follow-up when `attribution()` calls a lever inert. Bounded, because
      each extra arm is another pass under the one GPU seat.
- [x] **A held claim is a single seed** — closed 2026-12-01 (`AGENTS.md` rule 26).
      `counterfactual.repeatability()` reads the captures already on disk and separates the two kinds of
      disagreement the old code conflated: same protocol + same bytes + same seed answering twice is a
      fault against the **gauge** (charged to the box, never staffed against the game), while the same
      protocol answering differently across **seeds** makes the claim `flaky` — out of the believed
      column of `docs/MODEL.md`, out of `causal_held`/`causal_held_engine`, and a breach of
      `causal-claims-repeatable` (no `aaa=`: an answer nobody can repeat is not a measured cause). Asked
      once is `unknown`, rendered as "nobody has asked it twice". Captures are keyed by seed so a second
      sample is not overwritten, and comparison across protocols is refused. Proven on the real binary.
      **Closed by the allocator (2026-12-01, `AGENTS.md` rule 28):** `core/agenda.py` buys the second seed.
      A claim believed on one sample becomes an item — the *registered* experiment under a different seed —
      ranked against an open refutation and a queued hypothesis by gain inside an affordable tier, billed
      `supervisor:agenda` with the seat sampled around the call. A gauge that answered two different things
      about identical bytes and one seed now parks causal spend for a bounded `causal_gauge_quarantine_s`
      (default 1800 s), with the fault left on disk for a person; expiry lifts the refusal and erases
      nothing. A rerun against unchanged bytes is refused outright, and the receipt is written before the
      boot so a spend whose engine pass raised is still a bounded spend.
      **What is still open:** the allocator only ranks what the lanes already knew to record — there is no
      item for "the sampler cannot see this class of fact at all" (function-local state, and the sequence
      rules below), so those stay permanently `unknown` rather than becoming a question anybody is asked to
      answer.
      **Gains are now measured, not set (2026-12-01):** `Agenda.reconcile()` books each spend against the
      artefacts that followed it — `no-sample` when the second seed never landed, `settled-before` when
      somebody else closed the refutation, `reproduced` when a rerun only confirmed the bug — and
      `yield_stats()` reweights the ranking (`base × (0.5 + rate)`, the prior standing and self-declaring
      below `YIELD_MIN = 3` outcomes). The tool's own `ok` is not an input, and the tally reaches the feed,
      the journal and the cost block, so `3 bought silence` is something a run has to say out loud. Held by
      `test_the_allocator_learns_which_measurements_actually_pay_off` in both directions, plus a real-engine
      case that credits the boot from the bytes it produced.
      **What that calibration is not:** a rate over this project's few dozen boots is a local calibration,
      not a transferable estimate, and nothing yet protects it from a stretch in which one kind is simply
      unavailable — an emptied hypothesis queue drags `probe-hypothesis`'s observed count without ever
      costing it an opportunity. And nobody has measured whether the reweighting actually ships more
      features: that needs the day-long run, and no live unattended session has yet been observed paying for
      a re-ask at all.
- [ ] **Nobody may propose a claim but the design call.** `from_plan()` derives nothing (rule 23), which
      is right — but it also means abduction (§3.1's *hypothesis generation*) is entirely the model's in
      one completion, and a run that resumes reuses that plan. A cheap, honest source of candidates exists
      and is unused: the playtest lane already samples per-frame observables, and two observables that
      move together are a *candidate*, not a claim. Wire it as an insight (`.gamebuilder/insights.jsonl`)
      that a human or the design call promotes — never straight into `causal_claims`, which is how fiction
      gets a budget.
- [ ] **No operator door** (one-command rule, same as `gaps work`): there is no `gamebuilder perturb`. The
      lane runs as the agent's tool, the supervisor's probe, or by reading `.gamebuilder/perturb/*.json`
      and `causal_claims.jsonl`. Auditing a day of experiments is `jq` work until the run's closing cost
      block grows a causal line.
- [ ] **Only the main scene is intervened on**, exactly as in the invariant and playtest lanes: the
      milestones that live in other scenes are untested unless a role names them.
- [ ] **Never proven end-to-end on a live run.** The engine fixture proves the instrument; what has not
      happened on this box is one `autodiscovery` run where the design stated a claim, the two arms
      falsified it, the fixer was handed the attribution, and a later capture settled it against a sha.
      Until it does, the lane is asserted, not demonstrated.

## The abductive lane + the surviving model (2026-12-01, fourth pass on the paper) — proven, and what it still cannot say

`tests/test_abduction_lane.py` (52 tests, offline) and `tests/test_counterfactual_engine.py::AbductiveLoopEngineTests`
(real 4.7.2 boots) assert §3.1's third instrument and §3.5's outer loop: a candidate is queued only for a
fact an instrument recorded *moving with no known cause*; the enumeration is bounded (dovetail cap,
parsimony cap); the levers come from the offline scan, never from prose; falsy levers (`speed = 0`,
`shielded = false`) are seen — `raw or ""` once hid them all; every candidate is a claim `validate` accepts;
the question identity is shared by the design, the ledger, the captures and the abductor; a refutation earned
against other bytes returns as a question with both fingerprints in it; `docs/MODEL.md` is generated, cites
its artefacts, labels stale beliefs and lists what it cannot explain.

- [ ] **The ranking is an estimate, not a probability, and must never be read as one.** `posterior` is a
      Laplace count over usually zero-to-three measurements and `complexity` counts what a claim has to
      *name*; both are printed with their own label (`prior (unmeasured)`, `complexity N`) and neither is
      consulted by any gate. What is missing for the paper's real figure is a *predicted* effect size: a
      claim should state the expected magnitude and be scored against it, which turns `increase` into a
      falsifiable quantity instead of a direction. Blocked on the observable-provenance hole below (a
      magnitude the game chose to report is not a measurement).
- [ ] **Still no factorial design.** Same gap the counterfactual lane records: one lever per arm, so a
      coupling reads `inert`. The abductor is now the right place to *queue* a two-lever two-level design
      when `attribution()` calls a lever inert — `origin: "interaction"` with a `depth`-weighted
      complexity — and the harness needs the second intervention point (`gb_perturb.gd` applies one change
      per arm). Bounded by `max_replays`-style budgets, because each extra arm is another pass under the
      one GPU seat.
- [ ] **Co-movement between two observables is unused raw material.** `observations()` already holds
      per-frame series for every reported fact, so "these two move together" is computable today
      (`core/abduction.py` could ship `co_moves()` next to `_merge_series`). It is deliberately *not*
      proposed as a claim: correlation between two observables names no lever to force, and queueing it
      would put the loop's budget on a hypothesis it cannot intervene on. The honest landing place is
      `.gamebuilder/insights.jsonl` (rule 19's lane), which has its own probes and bounds — still to do.
- [ ] **The model card is a report nobody is obliged to read.** `docs/MODEL.md` is regenerated per feature
      and names the unexplained facts, but no role's toolkit or brief is *driven* by it yet — the rework
      brief carries the queue, the QA brief does not. If it stays unread, the fix is the blackboard's shared
      brief (`core/blackboard.py`), not a new gate: a fact a role never sees is a fact the loop does not know.
- [ ] **No operator door**, same one-command rule as `gaps work` and `perturb`: no `gamebuilder model` /
      `gamebuilder hypotheses`. Auditing the loop's beliefs is reading `docs/MODEL.md` (generated) or
      `.gamebuilder/hypotheses.jsonl` with `jq`. The closing cost block does now print
      `questions  N queued, M asked — the loop's own, from measured absences` (and the `supervisor:hypothesis`
      role row carries the boot count, sampled from the GPU seat), but the causal probe's own summary line
      still only reaches the feed and the journal, not the block.
- [ ] **The probe is one candidate per run and the best-ranked one at that.** Reasonable under one GPU seat,
      but it means the queue drains slowly and a candidate that ranks second all run may never be asked. The
      budget knob is `abduction_probe_per_run`; what is missing is a *policy* (round-robin over families,
      or "never probe a family twice in a row") rather than more boots.
- [ ] **Never proven end-to-end on a live unattended run.** `AbductiveLoopEngineTests` runs the outer loop
      against the real binary on a fixture; what has not happened on this box is one `autodiscovery` session
      where the loop invented a question nobody wrote, probed it, and the model card changed because of it.

## The instrument half: the harness reads the node itself (2026-12-01, fifth pass on the paper) — proven, and what it still cannot see

§3.2's instrument is the one that samples, and until now ours transcribed. Every observable the invariant
lane, the counterfactual lane and the model card reasoned about was whatever a `GBSpec.report` call was
handed — the accused's own transcript, read by the judge. `gb_spec.gd` now walks the live tree on every
sampled frame of every arm and records the nodes' own stored scalars under `Node/Path.property`, in a bag
that is never merged with the game's reports. `counterfactual.py` prefers it, refuses the pair when the two
disagree, and says which one it believed. `quality.py`, `chips.py`, `docs/MODEL.md` and the abductor's
ranking all read that provenance; `tests/test_counterfactual_engine.py` proves it on the 4.7.2 binary
against a game that lies and a game that says nothing.

What is still not bought, kept here rather than in a commit message:

- [x] **The spec lane has not been pointed at the instrument yet** — closed 2026-12-01 (`AGENTS.md`
      rule 25). `godot_cli_spec` hands the judge each trial's `observed` bag, `core/invariants.py` reads it
      through `counterfactual.observed_series`/`conflicts` (one matcher, one owner) and decides
      `monotonic`/`conservation`/`forbidden_value` on the node's own value when a node holds it; every
      verdict carries `via`, the evidence line cites the node it read, `rules-observed` breaches the `aaa`
      bar when a rule passed with the transcript as its only witness, and the capture stores its samples
      (`sampled`) so the abductor can read what was seen and not only what was decided. Proven against the
      real binary: a game reporting a counter that only climbs, while the player node's own value resets,
      cannot buy a pass; the same defect with no recorder is falsified from the node.
      **Still open, and it is not a small thing:** `distinct_members` and `guarded_transition` keep their
      subjects in `report_list`/`report_state`, which the scalar sampler cannot reach — their `via` stays
      empty (*unknown*), and the bar neither credits them as measured nor accuses them of being a
      confession. A membership rule therefore still rests entirely on the author's word, and closing that
      needs the sampler to store sequences (a node's child count, the members of an exported `Array`, the
      elements of a `PackedStringArray`), which is a bigger bag than the 400-key scalar inventory and has
      to be bounded before it is built.
- [ ] **The rule lane's list-valued rules are still unpoliced.** As above: `distinct_members` (the snake
      eating itself) and `guarded_transition` (dying without a hit) are judged on `report_list`/
      `report_state`, so a game can report a clean `cells` list while the real one duplicates. The sampler
      needs a sequence channel — `get_child_count()`, exported `Array`/`PackedStringArray` members, capped
      per key and per bag — and the judge needs the same prefer/refuse/unevidenced shape it already has for
      scalars. Until then `via` is empty for those two kinds and the honest statement is *nobody measured
      it*, which the `aaa` bar already refuses as `rules-measured` when the design promised the rule.
- [ ] **Facts that live only inside a function are still invisible.** The sampler reads stored properties off
      nodes; a counter that exists as a local inside one method, or a value reconstructed per call, is not in
      the tree and comes back `unevidenced` — correctly, but the loop cannot tell the author "expose it as a
      node property" any more precisely than "the harness found no such key". Listing the keys the sampler
      *did* fill in the `unevidenced` hint (nearest-name suggestions) is the missing ergonomics.
- [ ] **Ambiguity is a refusal, not a resolution.** Two nodes holding a property named `score` means the
      judge declines to pick one. That is the honest call and an annoying one: the remedy a role gets is
      "name the node", so the design phase should be able to ask for `Node/Path.property` spellings —
      `production.py` validates claims today but does not check the observable against a scanned tree.
- [ ] **`observed` is not yet part of the shrinker or the ledger.** `counterexamples.py` fingerprints a
      rule violation from reported values; an instrument-read contradiction is not recorded as an
      instrument fault (`note_inconsistency`) even though it is exactly the case rule 22 describes — the
      game and the node are two instruments, and one of them is wrong about the game.

- [x] **The engine lanes' capture directories were unbounded** — closed 2026-12-01 (`AGENTS.md` rule 27).
      Captures are keyed by scene *and seed*, so re-asking a question under a new seed wrote a new file:
      measured at 7 files / 501 KiB for one question set at six seeds, re-read per feature by `harvest`,
      `repeatability` and `observations`. `core/artefacts.py` now bounds `perturb`, `spec`, `playtest` and
      `env` from the writer, under `godot.capture_keep` (24; negative keeps everything), and never deletes
      a file any ledger cites — protection scans every `.json` mention in every ledger rather than a field
      list, because a vanished receipt is indistinguishable from the box losing evidence. `claims.json`
      (the lane's input) is not capture material; the sanity ceiling refuses bulk deletion outright; every
      drop names itself and its knob. Held by `tests/test_artefact_bounds.py` plus a real-engine case that
      never lets the directory exceed the cap across six seeds.
      **What it still does not do:** pruning happens when a lane *writes*, so a directory whose lane stops
      being called keeps its last pile (bounded, but not tidied until the next pass), and the protection
      scan is text — it cannot protect a file that a ledger referenced and then forgot while still
      believing the claim. Both are named here rather than papered over.

- [x] **The surviving model was a list, not a reduction** — closed 2026-12-01 (`AGENTS.md` rule 24).
      §3.3 asks for "minimal sufficient representations that retain explanatory power"; `attribution()`
      already answered which levers were responsible and `core/model.py` never read it. `Belief.necessary` /
      `Belief.redundant` and `ModelCard.sufficiency` / `uncompared` now carry the reduction, generated into
      `docs/MODEL.md` from the dataclass, with the two refusals that make it honest: nothing is called
      minimal unless a second lever was actually measured against it, and a fact the reduced model no
      longer reproduces is a named gap rather than a shorter list. Verified against real captures.
      **What it still cannot do:** redundancy is only ever *single-lever* — the lane intervenes on one
      variable at a time, so a pair that is redundant only together (an interaction) is invisible, which is
      the same missing instrument as the factorial item below rather than a new one. And "sufficient" here
      means "covers every observable an instrument actually sampled": a fact the sampler cannot see
      (function-local state, and the sequence rules above) is absent from the sufficiency check entirely, so
      a model can be sufficient for the measurable subset and silent about the rest.

- [x] **No co-movement / dependency probe** — closed 2026-12-01 (`AGENTS.md` rule 24). Which facts of the
      live tree changed within ±1 frame of each other is now measured (`counterfactual.covary`, classified in
      exactly one place), it promotes a `shared-lever` candidate in the abductor when a measured cause of one
      already exists, and the model card carries the pair inside its reduction. Verified against real
      captures: the causal fixture's live samples come back `coupled`.
      **Still open, deliberately:** this learns *co-movement*, not a causal graph — direction and
      confounding still need the experiment, and two levers that are redundant only *together* (a genuine
      interaction) stay invisible until perturbation goes multi-variable, which is the factorial item below
      and is a boot-cost decision, not a missing reader.

- [x] **No diversity instrument (§3.5 self-narrowing)** — closed 2026-12-01 (`AGENTS.md` rule 29).
      `core/diversity.py` measures the run's measurement attention from the artefacts the other lanes already
      wrote, says a named, counted sentence while the run is live when one lever/scene/seed carries the whole
      effort, and records it to `run_metrics.jsonl`. Missing denominators are `unknown`, never a percentage,
      and nothing at all is said below the habit floor or above a run that spread out.
      **What it deliberately does not do:** act, or buy anything. Diversity is a **tie-break** in
      `Agenda.decide` (equal price, equal measured payoff → ask about the unforsen corner) and is not a gain
      bonus, because ranking by unfamiliarity would spend engine boots on curiosity — the failure §3.3's cost
      constraint exists to stop. Whether even the tie-break improves long runs is an empirical question this
      box has not yet run long enough to answer; the number is recorded (`diversified` in
      `run_metrics.jsonl`/`agenda.jsonl`) precisely so a person can answer it from the ledger later.

- [x] **No positive control on causal experiments (§3.2 measurement validity)** — closed 2026-12-01
      (`AGENTS.md` rule 30). Verdicts resting on "no difference" now require the observable's gauge to have
      emitted more than one distinct value anywhere in the capture, per instrument bag, and come back
      `inconclusive` naming the missing control. Charged to untested explanations, never to falsifications,
      so it cannot veto a commit; verified against the real 4.7.2 binary, which now refuses to acquit a
      frozen `hud_version`.
      **What it still cannot do:** resolution is judged *within one capture*. An observable that some older
      experiment moved is still refused today — deliberate (an artefact from another experiment is not
      evidence about this one, the same currency rule as frame reviews and playtests), but it means a design
      that asks one claim per experiment will keep paying the control cost. The alternative, a cross-capture
      registry of "observables this game has been seen to move", is a small addition and is **not** built
      because it would weaken currency; if a real run shows the pair-claim advice being ignored, revisit it
      with the ledger of who measured what and when.

- [x] **Interactions were invisible: the perturbation lane moved one variable at a time (§3.3)** — closed
      2026-12-01 (`AGENTS.md` rule 31). `factorial_effect` runs four arms (untouched / A / B / both) in one
      boot under one seed, `_interaction()` is the single judge of what the pair did, and the model card
      carries a `**pair**` row so the reduction cannot drop either half and keep the effect. Verified
      against the real 4.7.2 binary: a combo that needs both a node property and a project setting comes
      back `synergy`, and the same lever tested alone is refused even an accusation.
      **What it still cannot do:** three or more factors (eight arms, and the design prompt refuses the
      request rather than billing it), and any *ordered* interaction — "A first then B" vs "B first then A"
      would need per-arm schedules, which the harness deliberately shares today so the arms differ by
      nothing but the intervention. If a real game shows a timing-dependent mechanism, the honest move is
      a new claim kind with its own arms, not a looser `moved()`.

- [x] **The lane could not ask *when* a fact moves, only *whether* (§3.3 time scales)** — closed
      2026-12-01 (`AGENTS.md` rule 32). `counterfactual.censorship()` reads the arm's per-frame samples: a
      refutation of a positive prediction is withheld when the tail is still monotone in the predicted
      direction and the threshold is reachable within a bounded extension. Charged to untested claims, so a
      short run no longer vetoes a commit; proven both ways against the real 4.7.2 binary (42 frames cannot
      say, 60 says held, `CausalLedger` stays empty).
      **What it still cannot do:** (a) a mechanism that steps every few frames is not rescued — the tail is
      flat, so it stays `refuted`; the honest fix is more frames, not a looser trend test; (b) nothing
      re-tunes `frames` automatically — the verdict names the number `ask_frames` and the agenda is what
      would have to buy it, which is the `reask-cause` lane's shape but for frame count, **not built yet**;
      (c) ~~§3.5's "rejected or marginal hypotheses acquire new explanatory relevance" is unimplemented
      for hypotheses~~ — closed the same day (`AGENTS.md` rule 33): `agenda` kind `revisit-refuted` buys
      one re-ask per hypothesis per set of bytes, only while the fact has no explanation at all, re-runs
      the registered question byte for byte, and books a surviving rejection as a boot that bought nothing.
      **What it still cannot do:** it is triggered by the *subject's* bytes only. A re-plan that changes the
      ontology (look target, feel numbers, milestones) without touching code deliberately does **not**
      re-qualify a question — the same experiment would be asked again for the pleasure of it, which is the
      recalibration this repo refuses twice already (`Protocol.fingerprint` excludes project bytes,
      `Plan.fingerprint` excludes cost). If a real run shows design-only changes genuinely overturning
      physical rejections, the honest move is a claim kind whose oracle covers the design change, not a
      second trigger here.

- [x] **The loop kept no timesheet of its own cycle (§2.4/§4)** — closed 2026-12-02 (`AGENTS.md` rule 34).
      `core/cycle.py` attributes `run_metrics.jsonl` + the steering receipts to the paper's phases (plus
      `construct`, declared), names the dominant one, measures `C_int` from the delivery receipts, and
      refuses the "is the human in the loop worth it" question below five features. Stdlib-only, so it
      structurally cannot gate; the only consumer is the closing cost block.
      **What it still cannot do:** a session's wall time is attributed whole to its role (the run log does
      not record where inside a session the minutes went) — only boots are split per tool. Per-tool
      wall time would need `Agent` to timestamp each call, which is a change to the session loop and is
      **not** built because it would be instrumentation paid for with the thing it measures.
- [ ] **Priors are still imposed from outside, never identified from data (§1, §2.2)** — the paper's
      third level of operation is "models constrained by human-defined priors enforcing symmetries and
      invariants", and it names the hard part: "the challenge is to identify such useful priors directly
      from data rather than imposing them externally". `core/invariants.py` only ever judges rules the
      **design** authored; nothing proposes a candidate from what the box has measured. The design (not
      built, deliberately left as the next paper item): `core/priors.py`, stdlib-only, reading the
      captures already on disk — an observable that never decreased across N captured runs becomes a
      *candidate* `monotonic` rule, a pair measured `coupled` becomes a candidate shared-variable rule, a
      state transition seen in every run becomes a candidate `guarded_transition`. Candidates land in
      `.gamebuilder/priors.candidates.jsonl` with their evidence and their sample size, are **never**
      enforceable (only the design's registered `invariants` are), are staffed as a registration proposal
      on the feed, and are refused below the same `unevidenced` floor the invariant lane uses. The bound
      that must not be negotiable: a candidate may no more change `Agent.allow_only` or a scorecard than a
      library listing can, or the loop has started writing its own laws.

## Observed on the live 2026-12-03 run (`snake_03122026`, 2 h, 2 features, 0 commits)

`autodiscovery "make a 3D neon snake, 60fps, grid-locked"`, 4761 run-log lines, 205 tool calls, ~318k
tokens, both features ending `unverified`, `run.json` reporting `done 0 failed 0 features 0`. Everything
below came from that log or from reproducing it against the 4.7.2 arm64 binary; all of it is fixed and
asserted (AGENTS rule 40 is the rule these became), and the log is kept in
`~/Workspace/snake_03122026/.gamebuilder/runlog/` as the primary source.

- `tools/gb_harness.gd` had been rewritten into `async func _run_screenshot()` — a keyword GDScript has
  never had — so `test`, `smoke` and `screenshot` failed **on the gauge** while QA, the bar, the chips and
  the reviewer all blamed the game (instruments are the install's now: drift is restored, a marked human
  patch is kept and named, and the agent has no write door on them at all).
- Three screenshot boots, three GPU-seat holds, three `Couldn't create Vulkan device (VkResult error -3)`
  — and the same command with `VK_DRIVER_FILES` on the Mesa lavapipe ICD renders real frames as
  `Vulkan 1.4.318 … llvmpipe`. Probed once, cached per binary+ICD, and a box that cannot make a context is
  declined with `no-gl` instead of paying for the dead boot again every feature.
- Both engineer sessions died mid-stream on their clocks (700 s / 180 s, 33 tool calls between them, one
  write). The second was the *repair* of the run's only blocker and got 180 s — an instrument-queued fix
  now gets the `repair_minutes` floor, and an author cut off having written nothing no longer convenes two
  measurement lanes onto three empty directories.
- The boot pass reported `FAIL exit=1` with **zero** diagnostics, because Godot's
  `Error: Can't run project: no main scene defined in the project.` matches none of the parser's
  signatures — a red verdict with no sentence in it, which the model answered by guessing (rule 5's failure
  with no text, in a costume nobody had looked at).
- 4191 of 4761 log lines were heartbeat `stats` rows: 88% of the file saying *still here* over the two
  hundred tool calls that explain a feature. And `◆ feature 2` for the first feature, because the header
  counted a list the outcome had already been published into.
- A role spent **123 s** of a 700 s session on `grep -rl "GBSpec" /home/donutloop …`, which timed out
  mid-search (recursive reads outside the jail are refused now, and the refusal names `fs_grep`/`fs_find`/
  `godot_cli_api`). The tool hint that should have prevented it named `godot_cli_inspect`, which reads the
  *project*, not the engine — the API door is `godot_cli_api`.
- QA closed `ok=true` and the feature still read `QA produced no machine-captured verdict`: red passes were
  never captured, so "the machine measured a failure" and "nobody measured anything" were one string. The
  interrupted feature likewise billed `0t 0c 0s`, and the config file the run answered from had an empty
  `"binary"` in the *project* file un-pinning the engine the operator pinned in their user file — the box
  booted an engine nobody chose, silently.

**Still open, deliberately:**

- [ ] **The GL policy is per-child, not per-process.** `VK_DRIVER_FILES` is passed to the engine pass that
      needs it (and never overrides an operator's own export). It is *not* exported into the run's
      environment on purpose — mutating the process env would leak a software rasteriser into every later
      subprocess, including ones that never touch GL, under a stamp that says `usable`. If a future lane
      needs GL outside `godot_cli._run`, the answer is a second probe beside that lane, not a global env.
- [ ] **`strip_display` vs the GL stamp.** `procs` pops `DISPLAY` for every pass and `xvfb-run` supplies its
      own; the stamp records the *engine's* banner, not the compositor's absence. A pass that ever needs a
      pre-existing DISPLAY must say so at its own call site.
- [ ] **Vision critique** (unchanged gap): frames are captured and hashed, `vision_inspect` reviews bytes
      under an art-bible target, and nobody can hold it to "this is a neon snake" — a VLM review with teeth
      needs a model we do not have on this box. The camera and the stamp stay honest in the meantime.
- [ ] **The perf floor is uncharacterised.** fps/draw-call numbers under llvmpipe are reported with their
      caveat (`renderer is a software rasteriser — these frame numbers are not a frame-rate measurement`)
      and gate nothing; a noise-floor study is what would let `aaa`'s frame gates mean anything here.
- [ ] **Setting the renderer coherently is still two calls.** `snake_03122026` ended with
      `rendering/renderer/rendering_method="forward_plus"` beside
      `application/config/features=PackedStringArray("4.7", "GL Compatibility")` — the runtime obeys the
      first, the editor and the export lane read the second, and every in-engine pass reported green while
      the project held two answers to one question. `scan_project` now files `renderer-features-mismatch`
      (warning, hint naming both halves — `RendererCoherenceTests`), but the *write* side is still
      `godot_cli_project_setting` called twice by whoever remembers both keys. The fix is one door — a
      `renderer=` argument on `godot_cli_new_project`/a small `godot_cli_renderer` that writes the pair and
      reads it back, the way the lighting lane refuses to believe a property it did not re-read.

- [ ] **The console reports; it does not schedule.** `gamebuilder/console.py` answers `/status` from the
      beat, the ledger, the roadmap, the host probe and the run log. It has no agenda term and buys
      nothing, on rule 29's argument: "you have not looked at the rest of the game" is not a feature with
      an instrument. If a diversity term ever becomes justified it belongs in `core/agenda.py`'s tie-break,
      not here.
- [ ] **`/status` is pull-only.** The feed's heartbeat carries the material changes; a periodic console
      repaint would be a second voice for facts the heartbeat already owns (rule 20). An operator who
      wants the snapshot every N seconds is asking for the run log tailed, which is what
      `.gamebuilder/runlog/<session>.jsonl` is for.
