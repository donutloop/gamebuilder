# godot-docs review — findings & to-implement list

Walking `godot-docs/` page by page. Baseline: 67 shipped tools (see
`gamebuilder/tools/`). Every candidate must be useful for gamebuilder — the
headless factory — and gets implemented with a test (AGENTS rule 1).

Status legend: `[ ]` candidate · `[x]` implemented · `[-]` rejected (reason)

## Page log

(format: `page — verdict — note`)

- `tutorials/editor/command_line_tutorial.rst` — READ. Full CLI flag reference.
  Already used: --path --headless --script --import --verbose --scene --resolution
  --quit-after --quit --export-release --check-only. Candidates spotted:
  --print-fps, --fixed-fps, --no-header, --log-file, --upwards, --benchmark(-file),
  --test, --disable-crash-handler, --gpu-validation, --main-loop, --doctool,
  --gdscript-docs, --recovery-mode, --write-movie, --frame-delay, --time-scale,
  --max-fps, --delta-smoothing, --disable-render-loop, --debug-stringnames,
  --clear-shader-cache, --single-window, --render-thread, --gpu-profile,
  --debug-collisions/paths/navigation, --debug-canvas-item-redraw, --debug-mute-audio,
  --export-pack/--export-patch, --main-pack, --convert-3to4, --dump-extension-api,
  --build-solutions, --accessibility, --xr-mode, --remote-debug/-server, --dap-port,
  --lsp-port, --audio-driver, --display-driver, --rendering-driver, --text-driver,
  --tablet-driver, --gpu-index, --accurate-breadcrumbs, --extra-gpu-memory-tracking,
  --generate-spirv-debug-info, --skip-breakpoints, --ignore-error-breaks, -d, -b,
  --profiling, --editor-pseudolocalization, --no-docbase, --gdextension-docs,
  --validate-extension-api, --dump-gdextension-interface(-json), --install-android-build-template.
- `engine_details/architecture/unit_testing.rst` — REJECTED. C++ doctest engine
  tests; `--test` needs an engine compiled with `tests=yes` (the shipped 4.7.2
  binary is not). gamebuilder's own gb_harness test lane is the right shape.
- `engine_details/file_formats/tscn.rst` — READ. Authoritative TSCN spec.
  Scanner (`godot_project.parse_scene`) already covers: header, ext/sub_resource,
  node parent chain, connections, script refs, load_steps. GAPS found vs spec:
  (a) a SECOND root (node with no `parent=` after the first) or a root WITH
  `parent=` — spec: "Godot will fail to import the file" — scanner silently
  treats it as a root child; (b) property values referencing undeclared
  `ExtResource("x")`/`SubResource("x")` ids (only `script=` is checked today);
  (c) sub_resource ordering — "the referring resource must appear *before* the
  reference to it"; (d) `;` comment lines inside a node property block are not
  skipped (only `#` is) — a `; x = 5` comment becomes a bogus property;
  (e) `format=` other than 3 is read but never flagged; (f) `groups=` keyword
  never parsed (useful info for playtest/spec lanes that use get_nodes_in_group);
  (g) malformed-scene hint still teaches `load_steps=N` as required — deprecated
  in 4.6+ per the spec.
- `tutorials/editor/project_settings.rst` — READ. Conceptual; project.godot is
  INI, many settings read once at startup. `godot_cli_project_setting` +
  scanner already cover it. No gap.
- `tutorials/inputs/inputevent.rst`, `handling_quit_requests.rst` — READ.
  Conceptual input-event flow. `input_bind`/`key_constant` + the invariant
  lane (presses mapped actions) already cover the practical side. No gap.
- `tutorials/export/exporting_projects.rst`, `feature_tags.rst`,
  `exporting_for_dedicated_servers.rst` — READ. Export workflow + feature tags.
  `godot_cli_export` covers it; dedicated-server = the `--headless`+Dummy
  approach gamebuilder already uses. No gap.
- `tutorials/performance/index.rst` — READ (toctree). `godot_cli_profile`
  already samples Performance monitors + per-frame times with a GL mode.
  `--benchmark` measures engine runtime, not the game — not a gamebuilder need.
- `tutorials/scripting/debug/overview_of_debugging_tools.rst` — READ. Editor
  debugger panels; not headless-relevant.
- `tutorials/scripting/logging.rst` — READ. Godot 4.5+ GDScript script
  backtraces; `godot_log.py` already parses the `at:` format used in normal
  runs. Crash backtraces need debug symbols (official binary lacks them).
  No gap.
- `tutorials/scripting/gdscript/warning_system.rst` — READ. GDScript warnings
  "may lead to runtime errors" and can be turned into errors via project
  settings. The lint pass (`gb_lint.gd`) force-loads every script (which
  compiles + emits warnings) but only reports *failures* (null loads) —
  warnings are never surfaced. CANDIDATE: surface GDScript warnings as notes.
- `tutorials/scripting/{scene_unique_nodes,groups,pausing_games,
  singletons_autoload}.rst`, `tutorials/scripting/logging.rst` — READ.
  GDScript idioms (prompt knowledge, not tools). gamebuilder already covers
  pause (SceneTree.paused check), autoload (GBSpec), groups (get_nodes_in_group).
- `tutorials/troubleshooting.rst` — READ. Common editor/perf issues; not
  headless-factory tool material.
- `tutorials/io/data_paths.rst` — READ. res:// is **read-only at runtime** in an
  exported game; user:// is the guaranteed-writable home for persistent data.
  GAP: the scanner checked `missing-loaded-resource` but never a runtime *write*
  to res:// — a save that passes every headless pass (writable project dir under
  `--path .`) and only fails in the export. Implemented (see list #3).
- `tutorials/assets_pipeline/import_process.rst` — READ. Imported assets
  (images/audio/fonts/3D) live in `.godot/imported/`; the *originals* are not
  exported, so `FileAccess` on one works in the editor and breaks in the export
  (`ResourceLoader`/`load()` is the door that resolves the imported copy). GAP:
  the read-side mirror of #3 was unchecked. Implemented (see list #4).
- Game-content tutorials (2d/3d/animation/audio/shaders/ui/physics/navigation/
  networking/rendering/math/i18n/assets_pipeline/plugins/platform/xr/migrating)
  — scanned by heading. These teach *making specific games*, not dev tools;
  their value is GDScript idiom knowledge for prompts, which `core/prompts.py`
  already carries. No new tools.

## To-implement list

1. **TSCN scanner hardening** (`godot_project.py` + tests): second-root /
   root-with-parent detection; undeclared ExtResource/SubResource references in
   ANY property; sub_resource declared-after-use ordering; `;` comment lines;
   `format!=3` flag; parse `groups=`; fix the load_steps hint.
   **DONE** — `godot_project.py` +114/-7, 16 new tests in
   `TscnFormatHardeningTests` (each mutation-checked: neutering the
   second-root, `;`-skip and node-ref checks each fails the run). `groups=`
   deferred — the spec lists the keyword but gives no syntax example, and a
   guessed parser is worse than none. The spec's own Ball + AnimationPlayer
   examples are pinned as false-positive guards. 101 tests green in the module.
2. **Surface GDScript warnings in the lint pass** — **REJECTED after
   measuring against the real 4.7.2 arm64 binary** (see Rejected). The premise
   ("warnings are emitted but dropped") is false: a headless `load()` emits
   **nothing** for a level-1 warning even with `gdscript/warnings/…=1` set —
   GDScript warnings are an editor/IDE feature. The only headless mechanism is
   warn-as-**error** (`…=2`), which prints `SCRIPT ERROR: Parse Error: …
   (Warning treated as error.)` and **fails the load** — and the existing
   `godot_log.SCRIPT_ERR_RE` already parses that form with the right file:line
   (verified). So there is no dropped output to surface, and a non-blocking
   advisory would need a second engine boot plus a debatable curated warning
   set, risking healthy builds blocked over style. Not worth it.
3. **Flag runtime writes to res://** (`godot_project.py` + tests) — **DONE**.
   data_paths.rst: res:// is read-only in the exported game, so a `FileAccess.
   open("res://…", FileAccess.WRITE)` is a bug no engine pass can see (headless
   validation runs against a writable project dir). The offline scan now raises
   a `res-write-readonly` **warning** (advisory — never blocks a milestone) with
   a hint naming user://. Deliberately narrow: a literal res:// path *and* an
   explicit WRITE/WRITE_READ mode; a read, a variable mode or a constructed path
   is never accused. Skips @tool scripts (editor context, res:// writable by
   design), tests/ and the gb_* harness (not shipped game code). 8 new tests in
   `ResWriteReadOnlyTests`, mutation-checked (disabling the check fails 2). 109
   green in-module; 289 across the scanner-heavy lanes.
4. **Flag FileAccess reads of imported assets** (`godot_project.py` + tests) —
   **DONE**. import_process.rst: the read-side mirror of #3 — an imported asset
   read with `FileAccess` passes every headless pass and breaks in the export
   (only the `.godot/imported/` copy ships). A `res-read-imported` **warning**
   now fires on `FileAccess.open("res://…<imported-ext>", …)` where the mode is
   absent (defaults to READ) or `FileAccess.READ`. Conservative by design: only
   extensions Godot always imports (images/audio/fonts/3D), a literal res:// path,
   and a mode check so a WRITE is left to #3 (never double-reported) and a
   variable mode is unknown (never accused). Native formats (.json/.txt/.cfg/…)
   are the *correct* FileAccess target and are never matched. Skips @tool/tests/
   harness like #3. 9 new tests in `ResReadImportedTests`, mutation-checked
   (disabling it fails 3). 118 green in-module; 289 across the scanner-heavy lanes.

## Rejected

- `--test` built-in unit-test runner — needs `scons tests=yes` engine build;
  shipped binary lacks it. gamebuilder's `godot_cli_test` harness stays.
- `--doctool` / `--gdscript-docs` API dumps — `godot_cli_api` already answers
  per-class from ClassDB with a cache; a full XML dump is a second source of
  truth for the same facts.
- `--convert-3to4` — gamebuilder only creates Godot 4 projects.
- `--write-movie`, `--gpu-validation`, `--debug-*` visuals — need a real GL
  context/viewport; the factory is headless and screenshots already go through
  xvfb + llvmpipe with the VLM review.
- `--benchmark`/`--benchmark-file` — measures engine runtime, not the game;
  `godot_cli_profile` already measures the game.
- `--recovery-mode` — editor recovery; gamebuilder is headless and rarely runs
  the editor.
- One-click deploy / remote debug / mobile export — device workflows, not
  headless-factory tool material.
- **GDScript warning surfacing** — measured on the real binary: headless
  `load()` emits no level-1 warning (editor-only feature); warn-as-error is
  blocking and already parsed by `SCRIPT_ERR_RE`. Nothing to surface.