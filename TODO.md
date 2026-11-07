# gamebuilder — TODO (live)

Status legend: `[ ]` pending · `[~]` in progress · `[x]` verified

- [~] **M0** Scaffolding: package layout, `pyproject`, config layer, CLI parser, `doctor` host probe
- [x] **M1** LLM client: stdlib SSE, delta tool_call reassembly, `reasoning` channel, `enable_thinking` toggle, backoff, 4-slot semaphore
      → *verified*: 21 offline tests + 8 live tests against `qwen3.8-flash-next` (`tests/test_llm.py`, `tests/test_live_endpoint.py`)
- [x] **M4b** MCP lane (Blender addon / Unity AI Assistant bridge): stdlib JSON-RPC stdio + streamable-HTTP
      → *verified*: 21 tests vs `tests/fakes/mock_mcp_server.py`, incl. hang/dead-server/500/SSE paths
- [ ] **M2** Session + context: JSONL entry tree, `CompactionEntry`, 70% trigger, `docs/STATE.md` writer, cut-point/keep-recent
- [ ] **M3** Safety: path jail, command guard, headless-only enforcement, memory watchdog (tiers + admission control)
- [ ] **M4** Tools: fs, shell, git_manager, unity_cli + log parser, blender_cli + `docs/ASSETS.md` provenance, docs
- [ ] **M5** Agent loop: Observe→Plan→Act→Verify, batched edits, circuit breaker→`docs/ERRORS.md`, milestone commits
- [ ] **M6** REPL: raw-mode line editor, live status bar (RAM/GPU/ctx%/milestone), slash commands, approvals, `/think`
- [ ] **M7** Templates (blender/unity), stdlib unit tests, README, end-to-end verification
- [x] **M-GODOT** **`godot_cli` — the engine that actually works on this box (P0, highest value).**
      → *verified*: 21 tests in `tests/test_godot_lane.py` against real Godot 4.7.2 arm64, incl. import,
      script-coverage lint, boot validate, assertion harness, perf monitors, PNG frame capture, guard.
      **Finding:** the operator's documented gate `$GODOT --path project/ --headless --quit` exits **0**
      with a syntactically broken `scripts/bad.gd` in the tree, because `--quit` only compiles scripts a
      loaded scene references. `validate()` therefore runs two passes: a force-`load()` lint of every `.gd`
      (regression-tested: reports `res://scripts/bad.gd:2`) and the boot pass. Worth upstreaming to their AGENTS.md.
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
- [ ] **M-VISION** **See the game: screenshot → multimodal critique loop (P0).**
      Verified: the endpoint accepts `image_url` parts and bills `multimodal_tokens.image` (1×1 white PNG →
      answered "white"). Without this the agent is authoring art blind and "looks good" is unverifiable.
      Add `vision.inspect(path|url)` + `gamebuilder vision <shot>` and a frame-capture primitive per engine
      lane. Critique must be against the GDD's Art Direction section, and an art milestone must not be
      committable without a frame in evidence.
- [ ] **M-STRUCTURED** **Strict `response_format` json_schema (P1 — verified working).**
      Strict json_schema round-tripped correctly (`{"health":3,"name":"Kai"}`). Use it for machine-checkable
      plans, acceptance criteria, GDD sections and verdict parsing instead of regex-scraping prose.
- [ ] **M-EVIDENCE** **Evidence ledger / anti-hallucination gate (P0).**
      No milestone commit, and no claim of "build/tests pass", without a machine-captured artefact: exit code
      + parsed log path + test-XML hash. The loop must be able to *disbelieve* the model.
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
      `blender` (Ubuntu's native arm64 4.0.2 + `python3-numpy`) and `git-lfs` are installed here now;
      still missing for AAA-style output: `assimp`, `gltf-transform`/`gltfpack` (Draco),
      `ktx`/BasisU + `astcenc` (compressed textures),
      `imagemagick`, `sox`, `fluidsynth` + soundfonts, `ccache`/`ninja`/`clang` for C++ lanes,
      `renderdoccmd` (frame capture). ffmpeg, node/npm, cmake, g++, zstd are already present.
      **Not available on this host at all:** an official linux-arm64 Blender (blender.org ships macOS
      arm64 only) and an official Linux arm64 Unity Editor — the blender lane is capped at what the
      distro package (4.0.x) supports, and any newer/community build must come via `GB_BLENDER_URL`
      with its ELF architecture checked before it is run.
      Blender-side: Cycles bake headless (`-b -P bake.py`) for diffuse/normal/rough+AO, decimate/LOD,
      UV atlas bake, glTF/FBX export with provenance → `docs/ASSETS.md`.
- [ ] **M-AUDIO** **Audio lane (P2):** ffmpeg `loudnorm` (EBU R128), sox synth SFX, soundfont music,
      piper TTS placeholder VO, mix buses + loudness test.
- [ ] **M-ANIM** **Animation lane (P2):** video→mocap on the local GPU (BVH) → Blender retarget → FBX;
      procedural/keyframe generation; importer rig config.
- [ ] **M-EXPORT** **Ship-it: Godot export templates are NOT installed (P1).**
      `~/.local/share/godot/export_templates/` is empty, so nothing can be built for any platform today.
      `gamebuilder init --only godot-templates` + `godot_cli.export <preset>` → Linux/Windows/Web artefacts.
- [ ] **M-NATIVE** **Native C++/Rust + web lanes (P2):** raylib/SDL3 (needs clang/ninja/ccache/cargo) and
      a Three.js/Babylon + Vitest/Playwright lane (node/npm present) — the most fully-headless-testable stack.
- [ ] **M-SNAPSHOT** **Whole-project checkpoint/rollback (P1):** an agent must be able to attempt a risky
      change across hundreds of asset/script files and revert it atomically.
- [ ] **M-GITPOLICY** **Reconcile the operator's push mandate with the guard (P1).**
      The existing AGENTS.md says *"Always push the commit: `git push origin HEAD`"* and my guard blocks
      `push` outright. Decide: opt-in `safety.allow_push` (default off, per-project, audited) vs. push stays
      human. Also needed: `pull --rebase` handling for a diverged remote.
- [ ] **M-MULTI** **Multi-agent roles (P2):** designer/gameplay/art/QA/engineer roles over the shared
      journal, git-worktree isolation per worker, scheduled within the 4-slot ceiling.
- [ ] **M-GPU** **GPU admission control (P1):** RAM admission exists; GPU work (Blender Cycles bake +
      VLM critique + a running game) must serialise with inference instead of stacking on the GB10.
- [ ] **M-CI** **Headless CI job (P2):** `gamebuilder ci --milestone N`, nightly full suite, HTML report,
      artefact store.
- [ ] **M-ZERO** **Zero-config, out-of-the-box, no learning curve (P0 — this is the product).**
      After `pip install gamebuilder`, bare `gamebuilder` must immediately work in any game folder with
      **no config file, no env vars, no flags, and no reading the README**. That means:
      1. **Auto-detect the engine** — `project.godot` → Godot lane; `Assets/`+`ProjectSettings/` → Unity lane;
         both → both. Never ask the user which engine they use.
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
        screenshot, unity compile, blender generate) never stall behind a `y` prompt;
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
> Unity is not even certain to be usable here: Epic and Unity publish no official Linux **arm64** Editor, so
> the Unity lane stays capability-gated and Godot is the primary engine until an arm64 Unity is proven.

- [ ] **M9** **Game-dev system prompt at turn zero.** The moment the shell/tools start, the injected system
      prompt must make the agent *a game developer on a DGX Spark* — not a generic coder. It must state up
      front: the Observe→Plan→Act→Verify loop, the mandatory `docs/` artefacts (GDD/STATE/ERRORS/ASSETS),
      the exact tool catalogue it has (`unity_cli.compile/test`, `blender_cli.generate`, `git_manager.commit`,
      `fs.*`, `shell`, `memory.status`), that Unity/Blender are **headless-only** (`-batchmode -nographics`,
      `blender -b`), that edits must be **batched** before a compile (domain reload is the cost), that the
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
      `gamebuilder init --only $(TOOLCHAIN)` (plan) then `init --apply --only $(TOOLCHAIN)`, defaulting
      to `godot,git-lfs,xvfb,blender`; `TOOLCHAIN=` chooses, `SKIP_TOOLCHAIN=1` keeps the old offline/CI
      behaviour, a failed download never aborts the install, and `godot-templates` (1.2 GiB) and `unity`
      (no official arm64 Editor) stay explicitly manual instead of being silently fetched.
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
