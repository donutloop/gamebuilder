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
produced nothing and the process still exited 0. Unity publishes no Linux arm64 Editor at all, so it
is not in the manifest and `init` will not fetch a binary it cannot verify.

`make install` ends by importing the installed tree from its own private prefix, checking the Godot
harness templates actually shipped in the wheel, and auditing the engines **by version**. A missing
required engine fails that audit rather than printing a green tick: an install that cannot compile,
test or screenshot a game is not installed. A template that
fails to ship kills the verify lane for installed users while looking perfectly fine in a
checkout. Other targets: `install-dev` (editable), `test`, `test-installed`, `live`, `doctor`,
`verify`, `toolchain`, `dist`, `uninstall`; `make help` lists them.

## Why it looks like this

The whole design comes from one observation: the bottleneck in agentic game dev was never the
model. It is **context management, toolchain integration and verification**. So:

| Decision | Why |
|---|---|
| Verify before you claim | A milestone cannot be committed unless a machine ran the engine and said so. `/commit` refuses with no captured verdict — the agent literally cannot lie about "build green". |
| Zero config is the product | `gamebuilder` in a folder detects the engine (`project.godot` / `Assets/`+`ProjectSettings/`), finds the Godot binary, probes the toolchain, picks the tools, seeds `docs/GDD.md`. No config file, no flags, no README required. |
| Batch CLI first, MCP second | `godot --headless`, `unity -batchmode -nographics`, `blender -b -P` are deterministic and need nothing running. MCP live sessions are an accelerator, not a dependency. |
| Memory is the real hazard | GB10 unified memory, no usable OOM-killer — an over-allocation hangs the box. Every heavy pass goes through an admission gate and a cgroup/`prlimit` cap, and the watchdog keeps `MemAvailable` above the floor. |
| Docs are agent state, not prose | `docs/GDD.md`, `STATE.md`, `ERRORS.md`, `ASSETS.md` are what the agent resumes from after compaction and what a human audits. |
| Stdlib only | The node may have no wheels. `psutil`/`rich` are optional; everything works without them. |

## Commands

```
gamebuilder                      interactive shell in this directory
gamebuilder new "<idea>"         START HERE: one sentence in, plans it and builds the first thing
                                 you can actually do (`--dry-run` shows what it would run)
gamebuilder run "<brief>"        one autonomous pass (CI/headless; exit code says the truth)
gamebuilder factory "<idea>"     UNATTENDED TEAM: seed it once, it builds forever
gamebuilder autopilot "<idea>"   the same loop with one session per feature (no role split)
gamebuilder steer "<note>"       talk to a run that is already going, from another shell
gamebuilder roadmap [--json]     read/edit the feature ledger the loops work from
gamebuilder doctor               what is installed, what is missing, what to do about it
gamebuilder godot [verb]         read or check the Godot project: audit · tree · refs · input ·
                                 validate · test · eval · scene · light · playtest (reads are free)
gamebuilder vision [shot]        what a captured frame actually shows (multimodal critique)
gamebuilder acceptance [feature] the plan's "done", answered criterion by criterion
gamebuilder evidence [--verify]  the claims the loop has made, with their artefacts re-checked
gamebuilder snapshot [--list | --rollback ID]  whole-project undo, untracked files included
gamebuilder art [--seed|--set|--json]  the look target the quality gates enforce
gamebuilder assets [audit|search|vendor|library]  the art budget measured from the files, and the
                                 open toolbox (59k CC0/CC-BY assets) it can legitimately come from
gamebuilder init [--apply]       plan (then install) the missing toolchain
gamebuilder status | tools | sessions
gamebuilder console [--once|--interval N|--json|--note "..."] [--serve|--port N]
                                 the operator's cockpit: spine, claims, host, cost ledger, and a
                                 key that runs the commands below — read-only until you press a key
gamebuilder gaps [--work]        the queue of unsettled claims (screen is free; --work schedules)
gamebuilder objective [--raise]  what "better" currently means, measured off the artefacts
gamebuilder host                 what the box will let you start right now, and why not
```

### The factory — one seed in, a team out

`gamebuilder factory "a neon 3D snake eats data packets on a grid"` is the intended way to use this
box. Nobody supervises it: each feature is worked by a **disposable session per role**
(`designer → engineer → [artist] → QA → reviewer`), then the factory itself commits — with QA's
captured verdict as `Verified-by:` evidence, never the author's summary — pushes if you passed
`--push`, and throws every session away. State survives in git, `docs/STATE.md` and
`./.gamebuilder/roadmap.json`; the model's context is not memory, it is scratch space.

Why a team and not one agent: author ≠ verifier is enforced as *capability*, not prompt manners. Each
role is handed a scope over the tool table — the schemas on the wire, the tool catalogue in its own
system prompt and every dispatch go through it — so QA has no write tools, the artist has no
`fs_edit`, the reviewer can read a scene (`godot_cli_audit`/`godot_cli_inspect`) but not change one,
and no role can commit or push. A role is never even *shown* a tool it may not call: briefing rules
it cannot obey are dropped and withheld tool names are scrubbed from its prompt, which is what stops
the wasted calls and the `0.0s [role-scope]` log lines that follow when prose outruns capability
(`tests/test_factory.py` and `tests/test_tool_scope.py` assert all of it). Sessions run strictly one
at a time, because this is
one GB10 shared with the inference server — and inside a session, a Blender bake, an engine boot, a
frame review and a live completion are sequenced onto the device by a single bounded seat
(`gamebuilder status` will tell you who holds it). It never runs out of work — an empty queue triggers a
re-plan rather than an exit; stop it with `.gamebuilder/AUTOSTOP`, Ctrl-C, `--features N` or
`--minutes N`. Quality is a measured bar, not a mood: `--bar aaa` adds fps/frame-time/draw-call and
"someone actually looked at it" gates, and an unmeasured gate is a breach, not a pass.

**The team is also scheduled, not just run** (`core/blackboard.py`, `core/lessons.py`,
`core/metrics.py`). Five amnesiac sessions per feature used to spend their first calls re-asking the
filesystem the same questions, to queue GPU passes for facts a file read already had, and to forget
the whole lesson when the transcript was deleted. Four governors close that, and every one of them is
about *cost* — none of them can loosen a gate:

* **Read once, brief five times.** The supervisor reads the project *offline* per feature — the
  structural scan, `docs/STATE.md`, the commit list, the ledger, the last evidence record, and the
  gates the bar will score this feature on — and hands the same bytes to every role, fenced as data
  that grants nothing. Anything it could not read is listed in `MISSING` and the role is told to go
  read it. Tool names the reading role does not hold are scrubbed out of the block.
* **Cheapest oracle first.** Before QA may take the device seat, the engine-free structural scan runs
  and, if it names a missing `[ext_resource]`/script/autoload, the engineer is sent back with the
  exact `file:line` and the hint — a named repair pass instead of five engine passes paying the GPU to
  discover what a file read already knew. That gate may buy a repair and may **refuse** a commit (the
  loop may not commit against its own measurement); it can never *pass* one, and QA still runs.
  With no `project.godot` there is nothing to scan and the gate does not fire.
* **Convene from data.** The designer stays out when the spec is already machine-complete — criteria
  agreed, verify command named, real detail, look target on disk — and the reviewer stays out only
  when QA's *captured* record already failed the feature, because a review can only add a refusal the
  bar is already making. Prose never skips anybody, and a QA that measured nothing skips nobody.
  Every skip is a feed line, a flag on the outcome and a field in the cost ledger.
* **Remember, and bill.** `.gamebuilder/lessons.json` keeps what the machine said when a feature fell
  over (captured exits, named breaches, acceptance defects, scope refusals) and retrieves the few most
  relevant lines into the brief of the role whose tools they concern — data, fenced and scrubbed, that
  cannot widen a role's toolkit. `.gamebuilder/run_metrics.jsonl` bills each role (turns, calls, how
  many were reads) and each feature (who ran, who was skipped and why, the captured exit, the
  scorecard, the frame numbers); `gamebuilder status` prints it as a `team` row and a run closes with
  a cost block.

Turn them off individually if you do not trust them — `--no-shared-brief`, `--no-precheck`,
`--no-lessons`, `--no-cost-ledger`, `--no-shots` — and the run behaves the way it always did. The
assertions live in `tests/test_process_lane.py` (and `tests/test_progress_shots.py` for the camera).

The numbers are not decorative, and neither is the shape of the lane: it was written after two real
runs on this box (one feature, 142 tool calls, **105 of them reads**), and those runs are what caught
the two bugs the fakes could not — a red `godot_cli_validate` whose diagnostics never reached the
model, and a `git diff` that had never once shown a file nobody had committed yet, which the reviewer
was reading as "nothing was done". The `reads` column is the number that tells you whether the shared
brief is earning its keep; if it stops falling, the supervisor is not reading enough.

What you see while it runs — one line per event with the clock on it, and one volatile line that
names the role and the **tool currently holding the box** (turns, tokens, elapsed vs budget). Free
RAM appears on that line only when it drops near the watchdog floor; a healthy number redrawn every
second is wallpaper, and wallpaper is how the operator stops reading the line. When the endpoint
refuses, the retry *and its countdown* appear there — `↻ empty · retry 3/4 in 2s` — and expire once
they stop being the present tense. Silence used to be the product's worst bug: a Blender batch and a
wedged run looked identical.

```
[09:14:02] ◆ feature 3 · Pickup spawner with a cooldown [pickup-spawner]
[09:14:02]   team: designer → engineer → qa → reviewer
[09:14:03] ▶ designer  designs the feature and writes its acceptance… · 2m00s
[09:14:05] ⠋ designer  designs the feature and writ…  ↻ empty · retry 3/4 in 2s  turn 3  9,520 tok  41s/2m00s
[09:14:41]   ✓ ⚙ godot_cli_test                12.5s 12 passed, 0 failed
[09:14:44] ✓ designer   6t 3c 39s docs_write_gdd ✓ 0s
[09:14:45] ▶ engineer  implements the feature · 2m00s
[09:16:03]   ✗ ⚙ godot_cli_validate 8.4s [godot-error] scripts/pickup.gd:12: expected "="
[09:17:20] ✓ engineer  14t 11c 1m39s · godot_cli_validate ✓ 6s
[09:17:21] ▶ qa        runs the engine's own checks and reports the … · 2m00s
[09:18:11] ✓ qa         5t 6c 51s · godot_cli_test: 12 passed, 0 failed
[09:18:12]   ✓ quality slice  6/6
[09:18:12] ✓ released  1a2b3c4d5
[09:18:12] ✓  3  1a2b3c4d5  27t  22c  4m10s  Pickup spawner with a cooldown
[09:18:12]     ↳ skipped: artist (blender missing)

  1 feature(s) shipped, 0 without a verified commit in 4m10s
  ✓  3  1a2b3c4d5  27t  22c  250s  Pickup spawner with a cooldown
  backlog 8 open · next Enemy patrol with a visible sight cone
  stopped feature budget reached (1)
  sessions ~/.local/state/gamebuilder/sessions

  team cost  4 role sessions · 27 turns · 22 tool calls (7 of them reading the project)
    designer   1 session(s) ·    6t    3c    2 reads
    engineer   1 session(s) ·   14t   11c    3 reads
    qa         1 session(s) ·    5t    6c    1 reads
    reviewer   1 session(s) ·    2t    2c    1 reads
    not convened  artist: needs blender on this box ×1
    memory      1 lesson(s), 1 of them repeats
```

**There is no turn cap.** A turn is one request to the model, not a unit of work: a session that
finishes in four turns may have shipped a feature, and one that takes two hundred may be re-writing
the same shader — so counting turns and stopping on the count stops the wrong thing, and did. The
loop iterates until the model stops calling tools, and the governors that remain all measure
something real: the feature's wall clock (`--minutes`, `minutes_per_feature`), the tool-call ceiling,
same-error repeats, and the same file rewritten twelve times. Ask for a ceiling when you want one
(`--turns N`, `--max-turns N`, `GB_MAX_TURNS`), and then a truncation is *announced*
(`· turn cap reached after N turns — work is incomplete`) rather than silently ending the run.

The timeline row and the summary row are the same renderer (`ui.factory_feed.outcome_row`), and the
costs are the **team's**, billed in the pipeline rather than on the success path: a feature that
burned four role sessions and then failed to prove itself has to say so, because `0t 0c 0s` on a
screen whose job is to be true reads as "the team did nothing and still failed". Only the volatile
line is ever rewritten — one writer per line, so a stray `logging` warning clears it, writes itself
on a clean line, and repaints. Over a pipe the feed emits no escapes at all, warnings included.

`gamebuilder sessions` reads the receipts that block points at: what each session cost (messages,
tool calls, milestones, halts), then `--show <id>` for one transcript.

`--quiet` keeps those stamped lines and drops the volatile ones (for `cron` and `| tee`); over a
pipe the feed never emits escapes anyway, and an engine pass still announces itself the moment it
starts. `tests/test_factory_feed.py` pins all of it — including "what is on screen *while* a role
is mid-tool", which is the assertion that the old output could not pass.

**Supervise it from another agent** with `--json-lines` (or `GB_OUTPUT=json`) on either unattended
command: stdout becomes one JSON object per event — `feature`, `role_start`, `tool`, `role_end`,
`quality`, `released`, `refused`, then a closing `report` whose `exit_code` is asserted to equal the
process exit code. It *replaces* the human plane rather than sharing stdout with it, so a supervisor
never has to strip colour, spinners or English:

```bash
gamebuilder factory "neon snake" --json-lines | jq -c 'select(.ev=="refused") | {status, error}'
```

### Steering a run that is already going (`gamebuilder steer`)

The unattended lanes build forever — that is the product — and the thing an operator does while
watching one is *want to change what it is doing*. Ctrl-C is too blunt for that and `/brief` is an
interactive command in an unattended run, so the lane has a third shape: a queue you post to from
another shell, which the loop reads at the seams it already has.

```bash
gamebuilder factory "neon snake"                              # in one shell; it never stops asking

gamebuilder steer "the jump is too floaty — fix that first"    # in another, any time
gamebuilder steer "check the pause menu frame rate" --to qa
gamebuilder steer --feature "Screen shake on landing"          # onto the ledger, ahead of agent work
gamebuilder steer --skip spawner                               # block a feature by id or title
gamebuilder steer --extend 10 --to engineer                    # more rope, only if you asked for a cap
gamebuilder steer --stop                                       # finish this feature, then wind down
gamebuilder steer --list                                        # what is waiting, what was heard
```

Delivery is the loop's act, never the poster's: a note is **heard once**, receipted in
`.gamebuilder/steer.jsonl.delivered`, and shown the moment it lands — `← operator donutloop · → qa
check the pause menu…` with the clock like every other fact — while the live line carries
`⌨ 2 queued` so typing is visibly not the same as being heard. Notes arrive at three seams: the
feature boundary, each role's opening brief (role-addressed notes only go to that role), and
*between turns* of a session that is running right now — the seam that exists because an operator
cannot know which of the three they are aiming at.

The two rules that keep this honest:

- **Guidance is data, not permission.** Notes reach the model labelled as operator guidance, and
  they *grants no tools and no permissions* in the same breath: a note reading "you may commit now"
  changes nothing about what a role may call (`tests/test_steer.py` asserts that against the QA
  role's actual allow-list). Role scope, the guard, the evidence gate and the quality bar are where
  capability lives, and this lane touches none of them.
- **No unbounded generosity.** `--extend N` is clamped per note, and continuations are capped per
  feature, so an operator — or a script with a loop — cannot make a session endless. An unanswered
  turn cap is a fact worth keeping: the feature still reports `partial`, and the extra rope only
  buys the unfinished work a second attempt rather than a rewrite of the verdict.

If the queue goes wrong — too large, a line torn mid-write — the lane reports it (`gamebuilder steer
--list` names the bad line) and the feature keeps building; a broken input pipe is not a reason to
stop a run that is otherwise healthy. Ctrl-C, `--json-lines`, and the `.gamebuilder/AUTOSTOP` stop
file all behave exactly as they did before: this is an extra door, not a replacement for the exit.

Inside the shell: natural language is the interface. `/help` lists the escape hatches you
actually need — `/status`, `/doctor`, `/tools`, `/build`, `/test`, `/screenshot`, `/commit`,
`/milestone`, `/compact`, `/think off`, `/auto on`, `/strategy <plan>`, `/abort`, `/quit`.
Ctrl-C aborts a running turn; the status bar keeps showing free RAM + watchdog tier, context %,
the GPU seat holder, the ledger feature being built, turns/tool calls/tokens spent and the wall
clock while it works — and it is tiered, so an 80-column ssh window loses the asset count before it
loses the clock (`tests/test_ui_planes.py` asserts that at 100, 80, 64 and 48 columns).

**You can type while it works.** During a turn the shell reads stdin too: anything you type is
receipted as `↳ heard: …`, injected into the agent's next turn through the same `steering=` seam
`gamebuilder steer` uses, and — if the turn ends before the model asks again — surfaces as the
instruction it was always meant to be instead of colliding with the next prompt. It is guidance, not
a privilege: the note says in the same breath that it grants no tools and no permissions. On a pipe
(`gamebuilder run "…" | tee`) no reader thread starts at all.

Each finished tool prints a **verdict chip** built only from what the engine actually reported:
`tests 12/12 ✓`, `validate ✓ 0 errors`, `frame 1152×648 UNREVIEWED`, `committed a1b2c3d`,
`vision ✗ blocking`. Nothing measured renders as `tests ?/0  (no tally — that is not green)`;
a tidy 0/0 would be an invention, and an operator who cannot tell "no tests" from "zero tests" has
no reason to believe the rest of the line.

### Watching and steering a run (`gamebuilder console`)

`gamebuilder console` is the operator's seat for a loop that is already going. It prints the same
facts the single-shot commands print — the spine ("is there a game yet?"), the unsettled claims, what
the box will let you start, what the team cost so far, the steer inbox — and then waits for a key:

```
gamebuilder console                     # refresh every 2s, keys at the bottom
gamebuilder console --once --json       # one snapshot, machine-readable, for a dashboard or CI log
gamebuilder console --interval 10       # a slower poll while an engine pass is doing its thing
gamebuilder console --note "the jump feels floaty"   # queue guidance without leaving the screen
```

Two properties, both asserted in `tests/test_ui_console.py`, because a second control plane is exactly
what this project cannot afford:

* **it is a reader.** Opening the console writes zero bytes into the project: no `docs/STATE.md`, no
  session log, no `roadmap.json`, no engine booted to read a version string. Whatever it could not
  read is shown as `unknown`/`missing`, never as a zero that flatters the run (the `status` command
  used to seed a GDD and then report `GDD ok` about the file it had just invented).
* **every action is a command you could have typed.** A key press builds an argv list and hands it to
  `cli.main()`, so the guard, the workspace jail, the memory admission and the one device seat are on
  the path — the parity test drives the action and the command and requires the same exit code, the
  same stdout and the same on-disk result. Keys for whole-project rollback and pushing are refused at
  parse time, not hidden: an unattended-loop operator cannot reach a RISK-tier tool from a cockpit,
  and neither can the model.

Off a TTY (CI, a pipe, a script) it prints the snapshot and exits instead of blocking, so the same
command that drives a terminal is safe to call from automation.

### The cockpit (`gamebuilder console --serve`)

The console is the keyboard seat; the cockpit is the same facts drawn in your own browser, for the
hours when the loop is running and you are not in that terminal:

```
gamebuilder new "a newsroom sim where the story must ship before the deadline"   # the front door
gamebuilder console --serve                 # prints http://127.0.0.1:8765/?token=… — open it locally
gamebuilder console --serve --port 0        # pick a free port (an occupied one names the fix)
ssh -L 8765:127.0.0.1:8765 spark-453b       # from your laptop: tunnel, then open that URL
```

The box opens no window and needs no display: it serves bytes, your browser draws them, and the page
ships as one self-contained document — no CDN, no font download, no build step — so it still works
over SSH on a Spark with no internet.

**It opens like a game does**: the name of your project, one question, one big button.

```
   making a game · 3 things shipped
   NEWSROOM SIM
   What do you want to build?
   [ a newsroom sim where the story must ship before the deadline ]  [ Start building ]
   ✓ What do you want to build?   → Build the next bit   · See what you made · Play it · Put it online
```

That is a guided flow, not a wizard that ticks itself. It is six steps (`ui/guide.py`) and the screen
puts the first *unfinished* one in front of you; the rest are small rows underneath, and optional ones
never hold the line. Each step carries the one command its button runs and the artefact that proves it
happened — a step is done when the file exists, **never** because you pressed its button. A step with no
safe command (publishing is the operator's own typed act) has no button, and says what to type instead.

**Two vocabularies, one set of facts.** The front of the page is what a person who has never opened a
terminal reads: *What it can do · What still needs doing · What we actually saw · What it cost*, with
"the ladder of 'is it a game yet?'", "the check that answers it", "free memory". Press `d` — or *developer
view* — and the same state fills the technical panels: spine, claims queue, evidence and cost records,
the device seat, the model's slots, and the file each number came from. `ui/guide.py` owns both wordlists
and the step table; the terminal console and the browser import them, so neither screen owns a copy that
could drift, and neither view keeps its own optimistic copy of the numbers.

| panel | the question |
| --- | --- |
| **right now** | not "building a feature" — *the engineer changing `script/player.gd`*, *the tester playing `main.tscn` with machine presses*, *validate ✗ 3 errors*, with the seconds each step has been running. Read from the journal the run itself writes (`.gamebuilder/live/`), checked against `/proc`: a loop that stopped answering is drawn as *went quiet*, and an idle panel does not animate at all. Below the sentences sits **the run's own transcript** — the same lines the terminal prints (`⚙ godot_cli_playtest`, `! same file rewritten 12× — circuit breaker suggests a new approach`, a role's bill of calls), mirrored into the journal by the writer rather than re-worded by the page, and folded to `×12` when a tool is called twelve times so the interesting rows survive. |
| **the ladder** | 0→100: the seven rungs, each *lit*, *red* or **hollow-and-dashed**. Hollow means nobody measured it, and it counts as neither held nor failed — an unmeasured game and a bad game must not look alike. |
| **the box** | who holds the one GB10 device seat and for how long, and how many of the model's four slots are busy. A quiet panel with the seat held is a 90-second engine pass; a quiet panel with the seat free is a loop that stopped. Those must not look alike either. |
| **screens so far** | captured frames, each labelled *looked at* only when vision reviewed **those bytes** (sha + mtime) — a PNG on disk is not proof anyone saw it. |
| **what it cost** | tokens, reads and wall-clock per feature, attributed the way the ledger earns them: role rows are billed while a feature runs, so the panel sums them into the feature row that follows. Reading `feature.tokens` would print 0 forever. |
| **claims / evidence / steer / checkpoints** | the queues and the receipts, each with the file it was read from, clickable into the drawer (⌘K opens anything). |

**A panel pointed at the wrong project says so.** The cockpit is jailed to the directory it was given,
so the honest answer to "what is the team doing" in an idle directory is "nothing is running" — and the
sentence now names the file it read, while `gamebuilder console --serve` looks one level wider (a
bounded, read-only scan of sibling projects) and prints the busy one plus the `--dir` command that opens
it. The hint lives in the terminal; the page still reads one directory and no other project's facts.

**The loop photographs the game.** Watching tool names is not seeing the game, so the factory takes a
picture of the build itself — once per feature, at the seam where QA has just measured it
(`--no-shots`, `--shots-per-run`, `--shot-gap` to change your mind). It asks the *tool registry* for
`godot_cli_screenshot` rather than booting an engine of its own, so the guard, the capability probe,
the jail, the memory admission and the one device seat all stay in front of it; dimensions come from
the PNG's own header; a file that turned out not to be a picture is recorded as a failed shot with its
reason, and an empty strip always says why. It is scenery on purpose: no gate, ledger or scope reads
the manifest, and a camera that throws costs a feature nothing.

Four properties, all asserted in `tests/test_ui_web.py` and `tests/test_ui_console.py`:

* **the front page does not speak developer.** A test walks the jargon list (`oracle`, `spine`, `rung`,
  `ledger`, `ration`, `claim`, `broker`, `artefact`, `gate`, `verify`, `precheck`, `sha256`, `psi`,
  `MemAvailable`) through the pre-fold markup, and the terminal board too. Where a word must stay — a
  filename in a source line — the *sentence* around it is written plainly by the read model itself; the
  translation table is applied to labels only, because a table that rewrites prose turns honest sentences
  into word soup.
* **completion is measured, not remembered.** `tests/test_ui_web.py` presses step 0's button with a runner
  that runs nothing and asserts the step stays unfinished, then writes the plan file and asserts it ticks.
  A wizard that congratulates you for clicking is how a broken game starts looking finished.
* **it is a caller.** The browser may ask for exactly two things — a key from the table the console answers,
  or a step number plus the sentence a step asked for. That becomes the same argv list handed to
  `cli.main()`. A body containing `argv`, `command` or `cmd` is refused with 400; there is no key for
  push/rollback/reset/clean/the shell lane; an answer that reads like a shell command (`; rm -rf /`,
  `sudo …`, `… && git push --force`) is refused as an answer, not sanitised. Actions are serialised: two
  tabs cannot run two engine passes at once, which is the factory's one-session rule refusing to be
  laundered through a second front end.
* **it stays on the box and inside the project.** Loopback bind only (`--host` does not exist, and a
  non-loopback bind is refused by name); a per-launch token on every request, so a page you happen to
  have open cannot drive a harness that can spend a GPU-day; artefact reads go through the project
  jail, so `?`, absolute paths and a symlink inside the tree that resolves outside it are all the same
  refusal. A missing artefact answers 404 with a reason, never an empty 200.

The keyboard still works for the people who want it: `n` new game, `1` next feature, `2` steer, `3`
claims, `4` objective, `5` the box, `6` evidence, `7` the team's bill, `r` refresh, `d` developer view,
`⌘K` anything, `?` the explanation. The terminal console answers the same flow with `↵` on the step it is
asking about. The page's own script is checked against a real JavaScript engine in the suite when one is
installed, and every key the panel prints is parsed by the real CLI parser first — that is how
`--max-features`, a flag that never existed, got caught here instead of in an operator's terminal.

### Reading the project (`gamebuilder godot`)

The engine already knows what is in a project; most of these calls exist so that neither the agent
nor you has to infer it from raw `.tscn` text. The read verbs spawn **no engine process at all** —
no GPU seat, no tokens — which is what makes them worth typing:

```
gamebuilder godot                      the project: settings, main scene, counts, import state
gamebuilder godot tree scenes/hud.tscn  the node tree with real classes and attached scripts
gamebuilder godot refs scripts/score.gd  who still references this file (ask before a rename)
gamebuilder godot input                 the input map — and it says so when there isn't one
gamebuilder godot audit                structural check: missing resources, bad parents, dangling
                                      connections; exit 1 means a CI gate should go red
gamebuilder godot validate [--force]   the verify gate; a replayed verdict is labelled [cached]
gamebuilder godot test --only test_score   one test, reported as narrowed and not as a suite
gamebuilder godot eval 'return InputMap.has_action("jump")'   ask the running project
gamebuilder godot scene res://scenes/hud.tscn --op add --parent . --name Score --type Label
gamebuilder godot light                     what the scene's lighting/post actually measures
gamebuilder godot light --apply             write the art bible's look into it, then read it back
gamebuilder godot playtest                  press the mapped actions, pump frames, measure the feel
```

`playtest` is the one that stopped "it feels good" being a matter of opinion. It injects the project's
own input actions through `Input`, pumps real process frames, and samples the running tree — so the
art bible's **feel contract** becomes numbers: how long the impact froze time, how far the camera
kicked, how many sounds the actions produced:

```
GODOT PLAYTEST: FAIL  res://scenes/main.tscn  (from art bible (Neon Arcade))
  contract: hit-stop 60ms · ≤180ms, 1 sfx/action, shake ≤0.60
  verdicts: frames-pumped=pass, actions-exist=pass, hit-stop=fail, shake-budget=unevidenced, sfx-per-action=unevidenced
    hit-stop [fail] measured=0.0 asked=60
      why: no time-freeze was observed after the impact action — the contract promises a 60 ms hit-stop,
           and an impact without one is the classic tell of a prototype rather than a game
```

A headless run uses the **Dummy** audio driver: `AudioStreamPlayer.playing` does flip true for a
stream's length (measured: 9 of 30 frames for a 50 ms clip) while nothing at all is mixed — so a play
edge proves `play()` happened, not that the action *sounded right*, or that the clip had anything in it.
Evidence of which action made which sound has to come from the game's own `GBFeel.sfx()`.
That is why the verdict vocabulary has three members and not two: **`unevidenced` is not `pass`** — the
`aaa` bar refuses on it, because a gate that accepts silence ships a silent game.
Instruments to wire: `GBFeel.sfx("jump")` beside the sound call, `hit_stop(ms)` where the freeze is
applied, `shake(amplitude, ms)` where it is requested.

`light --apply` is the one write verb here worth knowing about: it puts a `WorldEnvironment` (the
bible's tonemapper, glow, SSAO, sky, ambient tint, colour grade) and a key/fill/rim directional rig
into the scene, saves it, and then **reads the saved file back in a second engine pass** — naming any
property the engine would not hold. Enum values are resolved by name against the build's own enum
metadata, so `ACES` means whatever index *this* Godot calls ACES (4.7: 3) rather than a constant
someone hardcoded, and a name the build does not have is a refusal listing the ones it does. The
report is written to `.gamebuilder/env/<scene>.json`, and the AAA bar only accepts one captured during
the feature it is gating — a lit scene from last week is not evidence about this build.

It runs through the same registry the agent calls, so the guard, the jail, the capability probe and
the one GPU seat all apply — a debug command that skipped them would print a greener answer than
the agent ever gets. Exit codes: `0` the lane said yes, `1` it said no, `2` it could not be asked
(no binary, unknown verb).

### Shipping at quality (`gamebuilder art`, `gamebuilder assets`)

"Make it AAA" is a mood, not a requirement — so the loop does not accept it as one. What ships is a
**look target** that can fail you and an **art budget** that is measured, both of which cost nothing
to check (no engine, no GPU seat, no tokens):

```bash
gamebuilder art --seed "a neon snake eats data packets"      # the designer role authors this
gamebuilder art --set "palette=#0b0f1a,#1b2b4a,#3fd6c9,#ffd166"
gamebuilder art --set lighting=key_to_fill=4 --set perf=fps=60,frame_ms_p95=16.7
gamebuilder art --json
gamebuilder assets --budget max_tris_per_asset=200000        # exits 1 when the budget is breached
# and the two ways to satisfy it — generate the prop, or take a licensed one and prove it:
#   blender_cli_generate(name="hero", preset="crystal", textured=true,
#                        material_kind="panel", texture_size=512)
gamebuilder assets search -q "wooden crate" --types model     # public search; writes nothing at all
gamebuilder assets vendor polyhaven:wooden_crate_01           # dry-run: the variant and files it would take
gamebuilder assets vendor polyhaven:wooden_crate_01 --apply    # sha256, licence, credit, claims — or refuse
gamebuilder assets library --receipts                          # the bar's own re-check, printed
#   (installed by: gamebuilder init --only asset-library — probes the API, caches the licence texts)
```

`docs/ART_BIBLE.md` is rendered from `.gamebuilder/art_bible.json`, so the human doc and the machine
gate cannot drift. The target is opinionated on purpose — palette in hex, a key-to-fill ratio, a post
stack, a camera FOV, and a **feel contract** (`hit_stop_ms`, screenshake budget, coyote time, one SFX
per player action) — because an agent that is never told what AAA *feels* like never invents it. It
refuses anything it could not enforce:

```
refused: key:fill is 1.0:1 — anything under 2:1 is flat-lit and reads as a greybox, whatever the assets are
next: name a palette in hex, a key_to_fill of at least 2, and a frame target
```

Five honesty rules carry over from the evidence gates:

- **A verdict belongs to the target it answered.** Every `vision_inspect` record is stamped with the
  frame's sha256 *and* the look target's fingerprint; change the palette and every previous visual
  verdict stops counting, instead of quietly approving the new look on the strength of the old review.
  At the `aaa` bar, a frame that misses the palette, the lighting ratio, the readability rules or the
  polish floor is a FAIL with every test green.
- **The budget is read out of the files.** `core/assets.py` sums triangles from a `.glb`'s accessor
  table, texture megapixels from PNG/JPEG/WebP headers, and counts materials that are *actually*
  textured-PBR. A 2M-tri prop, an 8K texture, a flat-coloured material or a `.glb` that cannot be
  parsed are all breaches — the last one because an audit that reads a corrupt file as "0 triangles"
  is how a budget passes on a lie. `blender`'s own report agrees with the parser on the same file
  (14 tris either way), which is the oracle these numbers have.
- **A material without maps is placeholder art, and the loop can now author them.** The audit reads a
  `.glb`'s own material block, so `metallic`/`roughness` *factors* are not a look — `blender_cli_generate(textured=true,
  material_kind=metal)` synthesises tileable albedo/normal/ORM maps **from the bible's palette**
  (`core/textures.py`, stdlib PNG encoder, deterministic per seed) and binds them through the node
  graph the exporter needs. What makes them real rather than decorative: the maps tile (the noise
  lattice wraps, verified at the border texels against an independent oracle), they are not constant,
  the ORM channels follow the glTF packing convention, and the export *reports* which colour space
  each map landed in — a normal map left in sRGB is a shading bug the material block never mentions.
- **Borrowed art arrives with a receipt or not at all.** `assets vendor` takes models, sprites,
  materials, HDRI and audio from the open toolbox (Poly Haven, ambientCG, Kenney, SimReady, …) after
  checking the licence against the project's allowlist, requiring the credit line in
  `docs/CREDITS.md` when the licence has attribution duties, verifying the declared sha256 *and* the
  magic bytes, and re-measuring the catalogue's triangle/pixel claims out of the file. A refusal
  deletes what it downloaded — a half-vendored asset is an unlicensed file with a commit waiting in
  it — and `library_state()` re-hashes every vendored file before the commit, so editing one
  afterwards is drift, not a shipping feature. It takes a *variant*, whole: a material is its five-map
  set, not whichever file was biggest, and the `preview` variant is refused at the `aaa` bar instead
  of taken because it was cheap. Catalogue prose (titles, tags, creator names) is quoted data: the
  API itself lists them as `untrusted_fields`, and nothing a server wrote can move a role's tool
  scope.
- **Feel is measured, and what cannot be measured is named, never passed.** Hit-stop, camera shake and
  sound-per-action come out of an instrumented playtest (`godot_cli_playtest`, `core/feel.py`) that
  presses the mapped actions and samples the tree. Anything the harness cannot observe headless is
  reported `unevidenced` — and `unevidenced` breaches the `aaa` bar, because a gate that rewards
  silence is the gate that ships a silent game.
- **Lighting is measured in the engine, not in the frame.** A screenshot can look fine on an unlit
  scene and a scene can be fully lit while the frame is mid-transition — so `--bar aaa` asks the
  engine instead: `godot_cli_environment` writes the bible's look and reads the saved file back, and
  the gate needs a read-back from *this* feature whose measured values agree with the target. No
  `WorldEnvironment`, no fill light, or a key:fill that drifted from the bible is a breach — which is
  the honest description of what most generated games ship with.

What one GB10 will not pretend to do: no mocap, no photogrammetry, no baked-GI farm, and no
scanned-asset pipeline of our own — which is precisely why the shelf below exists: measured, licensed,
textured art is *borrowed* from the open toolbox and re-checked here, rather than synthesised and
admired. The textures the blender lane makes are procedural, tileable and palette-driven — which is
what a coherent style is actually made of — not a photograph of a rock. The target is a well-lit,
well-optimised look held to on every feature, not a texture-pack arms race; `TODO.md` keeps that
distinction on the record rather than letting "AAA" mean whatever shipped last.

### Borrowing art (`gamebuilder assets search|vendor|library`)

The open toolbox is ~59k free assets — 21k models, 31k sprites, 2.9k materials, 1.4k HDRI, 2.5k
audio/music from Poly Haven, ambientCG, Kenney, SimReady, Polyfork and others — over a public REST API
with no sign-in for search or download. `make install` (or `gamebuilder init --only asset-library`) sets
the lane up: it probes `/health`, caches the licence texts the project may ship, and writes the stamp
`doctor` reads. Then:

```bash
gamebuilder assets search -q "rusty metal" --types material --limit 5
gamebuilder assets vendor ambientcg:MetalPlates004            # plan only: the variant and its files
gamebuilder assets vendor ambientcg:MetalPlates004 --apply     # write them, or refuse with a reason
gamebuilder assets library                                      # reachability, counts, allowlist, budget
gamebuilder assets library --licence-text CC-BY-4.0             # the duties, quoted from the cached text
gamebuilder assets library --receipts                           # re-hash what the project already took
```

What the vendor lane will not let through: a licence outside `cfg.library.licenses` — CC0-1.0,
CC-BY-4.0 and MIT, the three the endpoint's own licence registry carries (`GB_ASSET_LIBRARY_LICENSES`
widens it, and share-alike or GPL belong there only after you have read them), an attribution duty whose credit
line is not in `docs/CREDITS.md`, a file whose bytes are not the file the record described, bytes that
disagree with the catalogue's triangle/pixel claims, and a `preview` variant at the `aaa` bar. A refusal
deletes what it downloaded; `assets vendor` without `--apply` writes nothing at all; the whole project
keeps `docs/ASSETS.md` rows, a receipt per asset under `.gamebuilder/library/receipts/`, and the
quality bar re-checks them before a commit. Knobs: `GB_ASSET_LIBRARY=0` switches the lane off (the
blender lane still generates props), `GB_ASSET_LIBRARY_URL` points at a mirror,
`GB_ASSET_LIBRARY_TOKEN` unlocks the few sign-in-gated downloads, `GB_ASSET_LIBRARY_MAX_MB` and
`GB_LIBRARY_ATTEMPTS`/`GB_LIBRARY_TIMEOUT_S` bound what one session may pull and wait for.

### Looking at the game (`gamebuilder vision`)

The endpoint is multimodal and the agent now uses it: a frame goes over as OpenAI `image_url`
parts and comes back as **data**, not prose — `blank`, `readable`, `observed`, `matches_brief`,
`missing[]`, `severity`, `fix` — judged against `docs/GDD.md`'s own *Art Direction* words rather
than anyone's taste.

```bash
gamebuilder vision                                   # newest .gamebuilder/frames/*.png
gamebuilder vision shot.png --ask "is the HUD readable at this size"
gamebuilder vision --probe --json                    # lane state: which frames nobody has reviewed
```

Each review is written beside the frame as `<frame>.review.json` with the frame's sha256, so it is
evidence and not a terminal flash: re-capture the frame and the old critique stops counting. The
same lane runs inside the loop as `vision_inspect`, and the quality bar refuses a visual claim
nobody looked at (`frame-reviewed`, blocking at `aaa`) — while a review that says *blank/black* or
`severity=blocking` refuses at **any** bar, because that is the case where we looked and the honest
answer was "nothing is rendering". A 1×1 or 200-byte "screenshot" is rejected before the endpoint is
ever billed, which is the classic way a visual gate gets faked. Exit codes: 0 nothing blocking,
1 the frame is blank/blocking, 2 no verdict at all (endpoint down, no frame, not an image).

### Checking the plan's "done" (`gamebuilder acceptance`)

The planner writes acceptance criteria into the ledger ("coins increment score; sound plays on
pickup"). Printing them into the engineer's brief was where their life ended — nothing ever checked
them, so "done" meant the tests the engineer chose to write went green. Now QA's own session answers
each criterion as **data** while its verify capture is hot:

```bash
gamebuilder acceptance                               # what is active/next, criterion by criterion
gamebuilder acceptance "coin pickup" --json          # for a supervising process
```

```
Coin pickup [coin-pickup] planned
  ✓ coins increment score
    ↳ test_coins.gd:test_score
  ✗ sound plays on pickup
    ticked with no evidence — not credited
  ✗ 1 of 2 acceptance criteria are not met (or were ticked without evidence)
```

Three rules, in the same direction as the evidence ledger: a `met: true` with nothing to point at is
not credited; no report at all (dead endpoint, prose instead of JSON, `{"criteria": []}`) means
*nothing was checked*, and the quality bar says so instead of reading silence as consent; and the
report is bound to the exact criterion words it answered, so rewording a criterion makes the old
verdict stale rather than convenient. The file is hashed into the evidence record, which means
rewriting it after capture shows up as drift and stops the commit. Exit codes: 0 every criterion
answered with evidence (or none were agreed), 1 something is unchecked or a blocking defect was
reported, 2 there is no ledger here to ask about.

## What it will and won't pretend to do

**Will:** build a polished, verified vertical slice in Godot (working today), or Unity C# where
a Linux arm64 Editor is supplied; run compile/test/screenshot gates; generate parametric assets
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
| Unity (batchmode) | capability-gated — no official Linux **arm64** Editor; supply `GB_UNITY_EDITOR` and it lights up |
| Blender (`-b -P`) | code-complete, gated on installing Blender (`gamebuilder init`) |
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
