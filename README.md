# gamebuilder

An autonomous game-development agent for a single NVIDIA DGX Spark node. Point it at a folder,
describe the game, and it plans, writes code, runs the engine headlessly, reads the errors,
fixes them, captures a screenshot, and commits a verified milestone — without you configuring
anything.

```bash
git clone git@github.com:donutloop/gamebuilder.git && cd gamebuilder
make install            # isolated venv + toolchain bootstrap + 'gamebuilder' on PATH

cd ~/mygame
gamebuilder                       # that's the whole setup
> make a 3D neon snake: 60fps, grid-locked AI food spawning, game-over screen
```

`make install` never touches system Python, and refuses to overwrite a `gamebuilder` command it
did not create. After the wheel it bootstraps the toolchain the wheel cannot ship (`godot`,
`git-lfs`, `xvfb`, `blender` — plan first, then apply; `TOOLCHAIN=` to choose, `SKIP_TOOLCHAIN=1`
for CI or an airgapped box, `RETRIES=n` per step, `TOOLCHAIN_STRICT=1` to make a missing recommended
lane fail the install). The bootstrap probes the apt mirrors and the release indexes **before** it
asks for a sudo password, classifies each failure, retries only what is actually transient, and
caches completed downloads under `~/.cache/gamebuilder/downloads` so `make toolchain` after an
outage resumes instead of re-pulling 900 MiB. Nothing is "installed" because a download exited 0:
payloads are checked by SHA256, by magic bytes and by ELF architecture against `uname -m`, and each
dep is then re-probed **by running it** — blender's check is the export lane, not `--version`.

aarch64 reality, measured here rather than assumed: blender.org publishes **no** linux-arm64 Blender
(the arm64 artefacts are macOS `.dmg`s), so the asset lane is Ubuntu's native `blender` package plus
`python3-numpy`, which the deb never declares and the glTF exporter imports — without it every export
produced nothing and the process still exited 0. A lane with no verifiable build for this host is
never offered: `toolchain.UNSUPPORTED` is where such a lane is recorded, and the installer says it
once instead of planning a download it cannot verify.

`make install` ends by importing the installed tree from its own private prefix, checking the Godot
harness templates actually shipped in the wheel, and auditing the engines **by version**. A missing
required engine fails that audit rather than printing a green tick: an install that cannot compile,
test or screenshot a game is not installed. A template that
fails to ship kills the verify lane for installed users while looking perfectly fine in a
checkout. Other targets: `install-dev` (editable), `test`, `test-installed`, `live`, `doctor`,
`verify`, `toolchain`, `dist`, `uninstall`; `make help` lists them.

## Why it looks like this

> Throughout this document, a line like `gamebuilder godot validate` names a **lane** the loop
> runs (and the agent's tool that calls it), not something you can type. Only the table above is
> executable.

The whole design comes from one observation: the bottleneck in agentic game dev was never the
model. It is **context management, toolchain integration and verification**. So:

| Decision | Why |
|---|---|
| Verify before you claim | A milestone cannot be committed unless a machine ran the engine and said so. `/commit` refuses with no captured verdict — the agent literally cannot lie about "build green". |
| Zero config is the product | `gamebuilder` in a folder detects the engine (`project.godot`), finds the Godot binary, probes the toolchain, picks the tools, seeds `docs/GDD.md`. No config file, no flags, no README required. |
| Batch CLI first, MCP second | `godot --headless` and `blender -b -P` are deterministic and need nothing running. MCP live sessions are an accelerator, not a dependency. |
| Memory is the real hazard | GB10 unified memory, no usable OOM-killer — an over-allocation hangs the box. Every heavy pass goes through an admission gate and a cgroup/`prlimit` cap, and the watchdog keeps `MemAvailable` above the floor. |
| Docs are agent state, not prose | `docs/GDD.md`, `STATE.md`, `ERRORS.md`, `ASSETS.md` are what the agent resumes from after compaction and what a human audits. |
| Stdlib only | The node may have no wheels. `psutil`/`rich` are optional; everything works without them. |

## Commands

There is **one command**. Everything else in this document describes lanes the loop runs, not
verbs you can type.

```
gamebuilder autodiscovery "<what the game should be>"        design it, build it, steer it live
gamebuilder autodiscovery                                    continue the session in this directory
gamebuilder autodiscovery --new "<new idea>"                 archive that session, start this one
gamebuilder autodiscovery --dry-run                          the team + the brief, with no engine and
                                                             no completion spent
gamebuilder --help
```

While it runs, **type in the same terminal** — that is the steering input. A sentence is guidance for
the next seam (feature boundary, role brief, between turns), receipted once by the loop; a leading
`/` picks one of the commands the loop already consumes: `/stop`, `/feature <text>`,
`/skip <feature>`, `/extend <minutes>`, `/status`, `/clear`, `/quit`. Ctrl-C finishes the current
feature and stops; Ctrl-D closes the input and lets the build continue. Nothing you can type widens
what a role is allowed to do — guidance is data, never permission.

Flags worth knowing: `--dir` (which project), `--features N` / `--minutes M` (the honest governors —
`--turns` is opt-in and says so when it truncates), `--bar slice|aaa`, `--push` (one plain audited
push), `--rollback-on-fail`, `--no-shots`, `--no-planner`, the four process opt-outs
(`--no-shared-brief`, `--no-precheck`, `--no-lessons`, `--no-cost-ledger`), `--json-lines` (machine
plane; the input lane stays shut because a prompt in a JSON stream is corruption), `--no-input`,
`--log-level`.

Exit codes, because these runs get supervised by other processes: `0` finished / `--dry-run` answered
the question · `1` it ran and did not get there, or a live run already owns the directory · `2` what
was asked cannot be asked · `3` the box is not ready (the local model did not answer) · `130` Ctrl-C.

### What `autodiscovery` actually does

One sentence in, and the first thing it does is **design the game** — not start writing scripts.
Style, palette, the perf and feel budgets, what gets made versus borrowed (and under which licence),
the scene/system/input architecture, and the milestone order with acceptance criteria and a verifier
per milestone. It is one strict-schema call whose answer is validated field by field, and a field
that no instrument can fail is **refused** (`plan-invalid`, naming the field) rather than softened:
"cinematic and AAA" cannot be checked, so it cannot be a target. Every number in the plan has an
existing instrument attached to it — the quality bar, the asset audit, the instrumented playtest, the
licence allowlist, the parsed `[input]` section, the acceptance lane.

It is written to `.gamebuilder/production.json` (fingerprinted) and rendered to `docs/PRODUCTION.md`
(generated — never hand-written beside the data), and the shared brief hands the same bytes to all
five roles, fenced as data that grants nothing. A resumed session keeps the design it is mid-way
through building; `--new` asks for another one. If the model returns prose instead of a design, the
loop falls back to an enforceable default **and says so**, both in the artefact and on screen — a
half-validated plan is the fail-open this lane replaced.

### Where the other 23 commands went

They were operator conveniences that kept growing into second implementations of the harness — a
`status` that seeded a GDD into directories it was merely pointed at, and a browser cockpit that
re-implemented half the CLI in JavaScript. Each lane still exists; what changed is who may start it.

| it used to be | now |
|---|---|
| `new`, `factory`, `autopilot` | `autodiscovery` — one door, session-aware (`core/runs.py` decides start vs continue) |
| `steer` | the terminal input lane (`input_lane.py`) while the run is yours; guidance only |
| `shell`, `run`, `console`, `console --serve` | deleted with `gamebuilder/ui/` — the terminal *is* the interface |
| `godot`, `vision`, `evidence`, `acceptance`, `snapshot`, `art`, `assets` | the agent's own tools (`godot_cli_*`, `vision_inspect`, `git_*`, `assets_*`), reached through the registry so the guard, the jail, memory admission and the one GPU seat stay in front of them |
| `status`, `tools`, `sessions`, `doctor` | the run's banner, its live line and its closing cost block; the run log in `.gamebuilder/runlog/` |
| `gaps`, `objective`, `host` | `core/broker_lanes.work()` — see the honest gap below |
| `init` | `make toolchain` / `make install`; `autodiscovery` refuses with the named fix when the box is missing a lane |

**The honest gap.** `gamebuilder gaps work` was the only door that ran the scheduler's oracles. It is
now `core/broker_lanes.work()`, which the loop can call and *nobody else can* — so the claim queue
only advances when the loop decides to advance it. Recorded in `TODO.md`; not pretend-working.

## What it will and won't pretend to do

**Will:** build a polished, verified vertical slice in Godot (the engine lane, measured on this
box); run validate/test/screenshot gates; generate parametric assets
through headless Blender; keep provenance for every asset; commit milestones with evidence; run
unattended for days as a scoped team that refuses to ship what it cannot prove.

**Won't:** ship AAA scope on one node. AAA is hundreds of people, licensed middleware and petabytes
of hand-authored art; what this delivers is a complete small-scope game built with AAA *technique*
hygiene — PBR with baked maps, compressed textures, R128 audio, perf budgets as tests, deterministic
verification, asset provenance. The AAA *bar* is measured and reported (`--bar aaa`), and the parts
still missing are itemised in `TODO.md` (M-AAA-2027) rather than waved at.

## Verification model

```
Observe → Plan → Act → Verify
                    │              │
                    │              ├─ godot_cli_validate  (script-coverage lint + headless boot)
                    │              ├─ godot_cli_test      (GB_RESULT tally; 0 tests ≠ green)
                    │              ├─ godot_cli_screenshot(xvfb + GL, real PNG)
                    │              └─ vision_inspect      (critique of those pixels, sha-bound)
                    └─ batch your edits, then one verify pass
```

`git_commit`/`git_milestone` require a verdict from a verify tool in the same session. The
circuit breaker stops the loop after the *same* failure twice, writes the diagnostic to
`docs/ERRORS.md`, and waits for `/strategy` — because an agent repeating a failing command
against an engine is the single most expensive way to burn an afternoon.

### Undo a feature (`gamebuilder snapshot`)

```
$ gamebuilder snapshot "before the shader rewrite"
  checkpoint cp-000002 4f9c1ab23 — 118 files
  roll back with: gamebuilder snapshot --rollback cp-000002
$ gamebuilder snapshot --rollback cp-000002 --reason "shader rewrite tanked the frame rate"
  restored cp-000002 — 118 files restored, 4 newer files left in place
  the state before this rollback is cp-000003      ← the revert is itself undoable
```

This is the case `git stash` cannot cover: untracked files — new scripts, downloaded assets — are exactly
what a bad agent run leaves behind, and exactly what a checkpoint must keep. The checkpoint is built in a
scratch git index, so your index and HEAD are never touched; rollback uses `git read-tree -u --reset`
because `reset --hard` and `clean -fd` are guard-blocked and that block must not be walkable around. Only
a *recorded* id can be restored, files created after the checkpoint are reported rather than deleted, and
`.gamebuilder/**` (evidence ledger, checkpoint registry, engine logs) is neither snapshot material nor
deletion material. `gamebuilder factory --rollback-on-fail` wires it into the loop — and reverts only on
QA's captured non-zero engine exit; a feature that merely failed to prove itself keeps its work, because
"we could not check" and "it is broken" are different facts.

### The ledger: claims are written down, then checked

What is trusted is a string the model typed, so it is never the only source. At the moment an
engine pass returns, the Agent hashes the log that pass just wrote and appends a record to
`.gamebuilder/evidence.jsonl`; the factory may not commit until those artefacts exist, hash, and
still say what the pass said, and the commit carries `Evidence-Id:` beside `Verified-by:`.

```bash
gamebuilder evidence                  # the last few claims and their artefacts
gamebuilder evidence --verify         # re-hash everything: exit 1 if a receipt no longer says it
gamebuilder evidence --json           # for a supervising agent, not for colour
gamebuilder acceptance "coin pickup"  # the criteria the plan set, and what answered them
```

Four ways a milestone used to lie are now refusals that name themselves: nothing on disk behind
"tests pass"; a log path the pass only claimed to write; a log edited or deleted after capture;
and a non-zero exit code wearing a green tally as a costume. Records are appended, never edited —
the sha is bound by a second line — because an audit trail you can rewrite in place is a rumour.

## Engine status on this host

| Lane | State |
|---|---|
| Godot 4 (headless) | **working** — validate / tests / profile / screenshot verified on GB10, incl. `--headless --quit` false-green fix |
| ~~Unity~~ | **removed** — no official Linux **arm64** Editor, no fake in `tests/fakes`, nothing on this box could verify it; a lane nobody can fail is not a capability (git history has the driver) |
| Blender (`-b -P`) | code-complete, gated on installing Blender (`python -m gamebuilder.install --only blender --apply`) |
| MCP live bridges | implemented (stdio + streamable HTTP), used only when the app is running and the project is trusted |

## Tests

```bash
make test                                              # 1386 tests, no endpoint needed, ~4 min
make test-serial                                       # the same suite in one process, ~5 min
make calibrate                                         # re-measure which modules need the box (~9 min)
make live                                              # against the real local model (+3 vision/LLM)
python3 -m unittest discover -s tests -t .             # same suite, straight from a checkout
GAMERBUILDER_LIVE=1 python3 -m unittest tests.test_live_endpoint
```

`make test` runs the suite in a process pool, but it is not a free-for-all: a module that *measurably*
takes the GPU seat, boots twenty real engines or holds an inference completion runs alone in a serial
`box` lane, because one GB10 has one device seat and the endpoint has four slots and neither promise
holds across worker processes. Which modules those are comes from `scripts/lane_probe.py` counting
spawns, handshakes and `GpuGate.acquire`s into `tests/lanes.json` — not from grepping test sources for
the word "godot". The runner's own contract (the box lane never overlaps, a hung module is killed by
process group and counted, nothing is silently dropped, a stale lane table fails the run) is asserted
in `tests/test_parallel_runner.py`. If `tests/lanes.json` has an entry missing for a module you added,
`make test` refuses to guess and runs it serially; run `make calibrate`.

## Config (all optional)

`~/.config/gamebuilder/config.json`, `.gamebuilder/config.json`, or `GB_*` env vars:
`GB_BASE_URL`, `GB_MODEL`, `GODOT_BIN`, `GODOT_PROJECT`, `GB_UNITY_EDITOR`, `BLENDER_BIN`,
`HOST_RESERVE_GIB`, `GB_ALLOW_SHELL=1`, `GB_MAX_TURNS`. Defaults are the values verified on
this machine: `http://127.0.0.1:8888/v1`, `qwen3.8-flash-next`, 262 144-token window,
4 concurrent sequences, 26 GiB host reservation.
