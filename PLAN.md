# gamebuilder — Execution Plan & Verified Host Facts

> *Historical.* Written while the repo still shipped a Unity driver; that lane has
> since been removed (nothing on this box could install, fake or fail it), the asset
> lane's Blender has since been replaced by sculta (`forma`), and the
> installer moved from `gamebuilder init` to `python -m gamebuilder.install`. Read the
> decisions as history; read `AGENTS.md` and `README.md` for what is true today.

## Verified host facts (probed 2026-11-05, `spark-453b`)

| Probe | Result |
|---|---|
| Machine | NVIDIA DGX Spark, `NVIDIA GB10`, aarch64, Ubuntu 24.04.5, kernel `7.0.0-1019-nvidia` |
| Memory | `MemTotal` 127,598,544 KiB (121.7 GiB), `MemAvailable` **11.6 GiB** at idle (LLM resident) |
| Cores | 20 |
| Endpoint | `http://127.0.0.1:8888/v1` live, `Qwen4-35B-FP8`, root `Qwen/Qwen4-35B-A3B-FP8`, `max_model_len=524288` |
| Native tool calling | ✅ `finish_reason=tool_calls`, well-formed `tool_calls[].function.arguments` |
| Reasoning | dedicated `message.reasoning` field + `usage.completion_tokens_details.reasoning_tokens` |
| `enable_thinking` | ✅ gates reasoning: `False` → 0 reasoning_tokens, 0.3s; `True` → 38 reasoning_tokens, 1.5s |
| **Multimodal** | ✅ **the endpoint sees images**: 1×1 white PNG → `"white"`, billed `multimodal_tokens.image=64` |
| **Structured output** | ✅ strict `response_format.json_schema` returned exactly `{"health":3,"name":"Kai"}` |
| Prefix cache | server reports `cached_tokens`/`created_cache_tokens` (currently 0 — prompt is not byte-stable yet) |
| **Godot** | ✅ **`Godot_v4.7.2-stable_linux.arm64` runs `--headless --script` on this aarch64 box** (found in `~/Workspace/Playground/prototype_omega`) |
| Operator's project | `prototype_omega/cybersnake3d/project` — Godot 4.5+ GDScript 3D game, `.gd`+`.gdshader`+`.obj`, with a 217-line AGENTS.md verify gate |
| Godot export | ❌ `~/.local/share/godot/export_templates/` empty — nothing can be exported yet |
| Present | python 3.12.3, psutil 5.9.8, rich, requests, PyYAML, git, xvfb-run, node, uv, nvidia-smi |
| **MISSING** | `blender`, `unity-editor`, `git-lfs`, `prompt_toolkit`, `pytest`, `tiktoken`, cargo |
| Disk | 2.3 TiB free |

### Consequences for design
1. **stdlib-only runtime.** No hard pip deps → `gamebuilder` runs on this box as-is; psutil/rich are *optional* upgrades with `/proc` + raw-ANSI fallbacks. Tokenizer = heuristic, **self-calibrated against server-reported `usage.prompt_tokens`** (no tiktoken).
2. **Missing Unity/Blender/git-lfs are not errors, they are capabilities.** Tool modules probe binaries at boot (`doctor`) and report `[missing]` + install hint; the loop then uses the fallback verify tier. `tests/fakes/blender` makes the asset verify loop testable today (it mirrors the real binary's habits, including exiting 0 when the embedded script raised, and `GB_FAKE_BLENDER_NO_NUMPY=1` reproduces the distro package's silent export failure). There is **no** Unity fake yet — nothing on this box exercises the Unity lane, and `doctor` says so instead of implying otherwise.
3. **Host is already near the floor (11.6 GiB).** The watchdog is not theoretical — it is the primary gate. Every heavyweight spawn goes through admission control + `RLIMIT_*` + process-group kill.
4. `MAX_NUM_SEQS=4` → hard client-side semaphore of 4 in-flight requests; exceeding it just queues the server and burns wall-clock.

## Milestones

- **M0** Scaffolding: package, `pyproject`, config layer, `cli`, `doctor` host probe.
- **M1** LLM client: stdlib SSE streaming, delta tool_call reassembly, `reasoning` channel, `enable_thinking` toggle, backoff, concurrency semaphore.
- **M2** Session + context: JSONL entry tree, `CompactionEntry`, 70% trigger, `docs/STATE.md` writer, cut-point + keep-recent.
- **M3** Safety: path jail, command guard, headless-only enforcement, memory watchdog w/ tiers + admission control.
- **M4** Tools: fs, shell, git_manager, unity_cli (log parser), blender_cli (provenance→`docs/ASSETS.md`), docs.
- **M5** Agent loop: Observe→Plan→Act→Verify, batched edits, circuit breaker→`docs/ERRORS.md`, milestone commits.
- **M6** REPL: raw-mode line editor, live status bar (RAM/GPU/ctx%/milestone), slash commands, approvals, `/think`.
- **M7** Templates, tests, README, end-to-end verification.
- **M8** `gamebuilder init`: one-shot toolchain bootstrap for the deps `doctor` finds missing (git-lfs, xvfb,
  blender aarch64, Unity Editor). Dry-run first, SHA256-pinned, no silent sudo, aarch64-honest about Unity,
  re-probe after install. See TODO.md for acceptance criteria.

## Decisions log
- **D1** Interactive `shell` is the flagship entrypoint; `run "<brief>"` retained for CI/headless.
- **D2** `docs/GDD|STATE|ERRORS|ASSETS.md` live in the *game project workspace* (the jail), not the harness repo.
- **D3** Approval tiers: `read` auto, `write` auto (jailed), `heavy` ask, `risk` always ask. `/auto on` relaxes `heavy`.
- **D4** Concurrency = 4 (mirrors `MAX_NUM_SEQS`); watchdog reserve 26 GiB (`HOST_RESERVE_GIB`).
- **D5** `init` owns dependency provisioning; `doctor` owns detection. They share one capability probe so
  they can never disagree about what is installed.
- **D6** Never claim a toolchain works because a binary exists — `init` finishes by re-running the probe and
  running a `--smoke` compile/export. Install-success == probe-success.
- **D7 Godot-first.** The brief names Unity+Blender, but the host decides: Godot 4.7.2 arm64 is installed and
  provably headless-runnable, while Unity/Unreal have no official Linux arm64 Editor and are not present.
  So the engine layer is pluggable, `godot_cli` is the primary verify lane (and the only one testable today),
  and the Unity lane stays fully implemented but capability-gated. Same journal, same loop, same safety.
- **D8** The operator's existing `prototype_omega/AGENTS.md` is the authority on Godot-4 rules for their
  projects; gamebuilder must honour it (and its `git push origin HEAD` mandate conflicts with the guard —
  see M-GITPOLICY).
- **D9** Art verification goes through the model's own eyes (M-VISION), because the endpoint is multimodal.
  "Looks good" is a claim; a captured frame is evidence.
