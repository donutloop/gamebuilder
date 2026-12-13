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
`git-lfs`, `xvfb`, `sculta` — plan first, then apply; `TOOLCHAIN=` to choose, `SKIP_TOOLCHAIN=1`
for CI or an airgapped box, `RETRIES=n` per step, `TOOLCHAIN_STRICT=1` to make a missing recommended
lane fail the install). The bootstrap probes the apt mirrors and the release indexes **before** it
asks for a sudo password, classifies each failure, retries only what is actually transient, and
caches completed downloads under `~/.cache/gamebuilder/downloads` so `make toolchain` after an
outage resumes instead of re-pulling. Nothing is "installed" because a download exited 0:
payloads are checked by SHA256, by magic bytes and by ELF architecture against `uname -m`, and each
dep is then re-probed **by running it** — sculta's check is the export lane (a real eval writing a
real `glTF` file), not `--version`.

aarch64 reality, measured here rather than assumed: the asset lane is **sculta**
(github.com/wrong-nebula/sculta, binary `forma`) — a ~1.7 MB pure-Rust headless polyhedral engine
that publishes static musl binaries for **both** linux architectures, pinned by version *and*
sha256 (v0.4.6 on this box: a beveled boolean-cut PBR prop exports to a real GLB in ~2 ms at ~13 MB
peak RSS, CPU-only, zero GPU). It replaced headless Blender, which shipped no linux-arm64 build at
all. A lane with no verifiable build for this host is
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
| Batch CLI first, MCP second | `godot --headless` and `sculta eval --strict` are deterministic and need nothing running. MCP live sessions are an accelerator, not a dependency. |
| Memory is the real hazard | GB10 unified memory, no usable OOM-killer — an over-allocation hangs the box. Every heavy pass goes through an admission gate and a cgroup/`prlimit` cap, and the watchdog keeps `MemAvailable` above the floor. |
| Docs are agent state, not prose | `docs/GDD.md`, `STATE.md`, `ERRORS.md`, `ASSETS.md` are what the agent resumes from after compaction and what a human audits. |
| Stdlib only | The node may have no wheels. `psutil`/`rich` are optional; everything works without them. |
| The model proposes, the instrument disposes | No model-authored claim can certify itself. Every "it works" must be matched by a capture the engine wrote — the closed-loop-science literature's own cure for a generator grading its own hypotheses (see *Reference* at the end). |
| Observation is not explanation | A loop that only ever watches the game fits its own observations: two variables that always move together make a confident, wrong story. `godot_cli_perturb` runs the same seeded play twice with **one thing changed on purpose**, and an explanation the design relies on, measured broken, refuses the commit at both bars. |
| Curiosity is a lane, not a mood | The loop had observation, falsification and intervention but no *generator*: the only causal questions it ever asked were the ones a design completion wrote once, at the start of the session. `core/abduction.py` now proposes the next experiment — but only about a fact an instrument recorded **moving with no known cause**, ranked by gain-over-cost, and believed by nobody until a capture decides. |
| A model has to be written down | `docs/MODEL.md` is generated from the captures: which levers the game answers to, which were measured inert, which facts it never reports, and what remains unexplained. Beliefs measured against other bytes are labelled stale rather than silently believed or quietly dropped. |
| The instrument does not take statements from the accused | Every observable used to be whatever `GBSpec.report` was handed, so a game could satisfy a causal claim by echoing its own lever into a reporter. The harness now reads the live node tree itself (`observed`), decides on that reading when it exists, refuses the pair when the two disagree, and says `observed via engine` when the number was measured rather than confessed. |

## The shape of a run

One command, five disposable sessions, one instrument that is allowed to say "yes".

```
   you, in one terminal
   ───────────────────────────────────────────────────────────────────────────────
   $ gamebuilder autodiscovery "make a 3D neon snake: 60fps, grid-locked AI food…"
   typing here steers · Ctrl-C finishes this feature and stops · Ctrl-D detaches
                                    │
                                    ▼
┌──────────────────────────────────────────────────────────────────────────────────┐
│ core/runs.py   a live run owns its directory: decided from /proc, never from a   │
│                claim in run.json. Dead run → continued. Torn file → .corrupt.    │
└────────────────────────────────────┬─────────────────────────────────────────────┘
                                     ▼
┌──────────────────────────────────────────────────────────────────────────────────┐
│ 1. DESIGN, ONCE                          core/production.py                      │
│    one strict-schema completion → look · palette · perf · feel · assets+licences │
││    · scenes/systems/input · milestones+acceptance · INVARIANTS (rules the game  │
││    must obey) · CAUSAL CLAIMS (what causes what, in a closed vocabulary).       │
││    Every field must name an instrument that can FAIL it, or the whole plan      │
││    is refused with [plan-invalid] naming the field.                             │
└────────────────────────────────────┬─────────────────────────────────────────────┘
                                     ▼
┌──────────────────────────────────────────────────────────────────────────────────┐
│ 2. PLAN THE WORK        core/roadmap.py + core/generate.py                       │
│    the offline scan (no engine, no seat, no tokens) names measured absences →    │
│    each becomes a feature carrying the command that will stop reporting it.      │
│    Nothing invented to look busy; when the backlog is empty it is *produced*.    │
└────────────────────────────────────┬─────────────────────────────────────────────┘
                                     ▼
┌──────────────────────────────────────────────────────────────────────────────────┐
│ 3. CONVENE A TEAM                  core/factory.py  (max_concurrent_sessions = 1) │
│                                                                                    │
│    designer → engineer → artist → QA → reviewer        one session at a time,     │
│                                                            ever — one GB10, one    │
│                                                            inference stream        │
│    each one is disposable (no transcript carries over) and capability-scoped:     │
│    ToolScope filters the wire schemas, the prompt catalogue AND every dispatch.   │
│    QA cannot edit. The artist has no fs_edit. Nobody but the factory commits.     │
│                                                                                    │
│    shared brief (core/blackboard.py) is read ONCE per feature and handed to all   │
│    five — fenced as data that grants nothing, scrubbed of tools the reader lacks. │
└────────────────────────────────────┬─────────────────────────────────────────────┘
                                     ▼
┌──────────────────────────────────────────────────────────────────────────────────┐
│ 4. EVERY TOOL CALL THROUGH THE REGISTRY          gamebuilder/tools/*             │
│    Guard → WorkspaceJail → capability probe → MemoryWatchdog.admission()          │
│    → cgroup scope (systemd-run/prlimit) → the ONE GPU seat → process-group kill   │
│                                                                                    │
│    godot --headless (validate·lint·test·profile·playtest·spec·perturb·eval·scene) │
│    sculta eval --strict (mesh·texture)   vision (VLM over the PNG bytes)         │
└────────────────────────────────────┬─────────────────────────────────────────────┘
                                     ▼
┌──────────────────────────────────────────────────────────────────────────────────┐
│ 5. THE HONESTY BOUNDARY          the only place a feature becomes "done"          │
│    captured verify verdict · evidence ledger · acceptance report · quality bar    │
││    structural pre-QA gate · library receipts · frame-review currency · feel ·    │
││    falsified invariants · explanations an intervention broke.  All of them can   │
││    only ever REFUSE. Nothing here makes a feature pass, and no model-written     │
││    sentence is an input to any of them.                                         │
                                     ▼
             sha + captured verdict + Evidence-Id  →  commit  →  docs/STATE.md
             (`git_rollback` is Tier.RISK: never automatic, always undoable)

   what the run leaves behind in .gamebuilder/ (all append-only, all auditable):
   evidence.jsonl · acceptance/ · frames/ · playtest/ · spec/ · counterexamples.jsonl
   perturb/ · causal_claims.jsonl · hypotheses.jsonl · model.json · livelock.json
   NEEDS_OPERATOR.md · insights.jsonl
   lessons.json · run_metrics.jsonl · runlog/ · live/ · runs/ · env/ · checkpoints.jsonl
                                                            (and docs/ for the human)
```

## Who may decide what

The whole design is this table. It comes from the same place as the closed-loop-science literature:
**the thing that generated a claim may not be the thing that grades it** — "the same AI that
generates a hypothesis may also judge its success, potentially collapsing the distinction between
theory and experiment". So the model proposes, an instrument disposes, and the receipt is a file.

```
   the model                        the instrument                     the ledger
   ────────────                     ──────────────                     ────────
   "the feature works"      ──►     godot boots, compiles,      ──►    evidence.jsonl
                                    runs the test lane                  sha256(verified by a
                                                                         captured log)
   "the look is neon"       ──►     the PNG bytes + VLM         ──►    review stamp
                                    critique of those bytes             sha256 + target fp

   "the score can't fall"   ──►     a SEEDED PLAYTEST of        ──►    counterexamples.jsonl
   (never believed on its            what the game reports               one per rule broken,
    own word)                        through GBSpec                      with a repro

   "X causes the score"     ──►     THE SAME PLAY TWICE, one     ──►   causal_claims.jsonl
   (never believed on its             variable forced                    both arms, the engine's
    own word)                         (godot_cli_perturb)                read-back of the lever

   "what should we ask        ──►     an instrument-recorded      ──►   hypotheses.jsonl
    next?" (the loop's own            absence: a fact that MOVED          ranked, priced, and
    question, never a wish)            with no lever answering to it       marked untested — only a
                                       (offline scan + captures)          capture ever answers it

   "this is what the game     ──►     the captures, rendered       ──►   docs/MODEL.md + model.json
    answers to"                       by one renderer                     every line cites its
                                                                           artefact and its bytes

   "it is done, commit"     ─╳─     ── nothing in the model ──         the factory commits, on
                                    column decides                      QA's capture or nothing
```

## The box (why so much of this is about resources)

```
   one NVIDIA DGX Spark · aarch64 · 20 cores · 121 GiB unified · NO USABLE OOM-KILLER
   ┌────────────────────────────────────────────────────────────────────────────┐
   │ inference: 127.0.0.1:8888 · 262 144-token window · MAX_NUM_SEQS=4          │
   │            → the client's semaphore is load-bearing, not cosmetic          │
   │ device:    safety/gpu.py = ONE seat. godot boot / VLM frame review      │
   │            queue behind it and never overlap a live completion. The asset  │
   │            lane (sculta) is CPU-only and deliberately takes no seat.      │
   │            (tests/test_gpu.py measures max observed concurrency == 1.)     │
   │ memory:    every heavy pass through MemoryWatchdog.admission() + cgroup,   │
   │            keeps MemAvailable ≥ 10 GiB; over-allocation here HANGS the box │
   │ output:    byte-capped tails, process-group kill, full log kept on disk    │
   └────────────────────────────────────────────────────────────────────────────┘
   The same one seat is what makes the parallel test lane serialise the modules that take it
   (`tests/lanes.json`, measured by `make calibrate` — never hand-written).
```

## The closed loop, and what it does when it cannot get unstuck

A real 26-hour run on this box ended with **0 features shipped, 0 tracebacks, 190 engine boots and
10.4 M reviewer tokens spent asking the same question in the same way**. Nothing crashed; a default
had quietly decided to quit on the operator's behalf, while the same named blocker was reported on
every single feature and nobody was ever assigned to it. So stopping is a person's job, and a
failure buys a *move*:

```
        a feature fails
              │
              ▼
   ┌───────────────────────────────────────────────────────────────────────┐
   │ retry → repair → decompose → rotate → breakout → rest                 │
   │   each rung is bounded per target, entered at `repair`, and a stuck    │
   │   feature is never the very next thing run (rotate goes via            │
   │   roadmap.next(exclude=…)); a host refusal goes straight to `rest`.    │
   │   `decide()` has NO `stop` answer for any signal shape — that is a     │
   │   test, not a comment: the loop does not stop itself.                  │
   └───────────────┬───────────────────────────────────────────────────────┘
                   │ the only exits are a person's:
                   │ /stop · .gamebuilder/AUTOSTOP · --features · --minutes ·
                   │ --stop-after-failures N (default 0 = never quit on failures)
                   ▼
   six ledgers remember across the disposable sessions (core/livelock.py, counterexamples.py,
   counterfactual.py, abduction.py, insights.py, lessons.py):

     verdict ledger     same refusal + same bytes ⇒ stop paying for the reprint
     wait-for graph     reviewer → release → reviewer is a deadlock; name it, do not wait
     fixed point        inputs unchanged, nothing shipped, authors wrote nothing ⇒ reprint
     causal ledger      two arms per claim; an explanation measured broken stays open until a
                        later capture stops reporting it
     question queue     what the loop wants to ask next, priced; an answered question is never
                        re-queued, an unasked one is never believed
     escalation         .gamebuilder/NEEDS_OPERATOR.md — one writer, changes no verdict

   Replayed against that real run, the reviewer guard alone would have declined to bill
   6 577 457 of its 10 387 868 reviewer tokens (~63%) — and still refused every one of those
   commits, because the standing objection is kept when the reprint is skipped.
```

## The invariant lane: rules as data, falsified by playing the game

Logic was the last thing the loop could only *describe*. The design now states rules in a closed
vocabulary, and an instrument tries to break them (the paper's neurosymbolic scaffold, applied to
games — see the reference at the end).

```
   docs/PRODUCTION.md                the plan's `invariants`, each one already validated against
   "the score never falls"           a closed vocabulary or refused at design time:
   "the snake never overlaps           monotonic · conservation · forbidden_value · distinct_members
   itself" (as data)                  guarded_transition · event_after_input · reachable
                                       input_mapped · nodes_exist · no_project_errors
                                     (a rule that cannot fail — `x == x`, an empty forbidden set,
                                      a liveness window of 0 — is REFUSED, not credited)
        │
        ▼
   godot_cli_spec  ──►  templates/godot/gb_specrun.gd        ONE boot, N seeded trials
        │                · schedules drawn from the project's own InputMap
        │                · the game's RNG frozen per trial (`seed()`) so a repro reproduces
        │                · the LIVE node tree sampled, so a node built in _ready() exists
        │                          (which is how the snake project's boot test lied)
        │                templates/godot/gb_spec.gd  (GBSpec)
        │                  the game reports its own facts: report / report_list /
        │                  report_state / event
        ▼
   core/invariants.py       the ONLY judge (offline unit-testable, identical for the chip,
        │                    the bar and the ledger — one voice per fact)
        │                    pass · fail · **unevidenced** — and unevidenced is NEVER a pass:
        │                    a game that never reported a fact gets a named missing
        │                    measurement, not a green tick
        ▼
   core/counterexamples.py  .gamebuilder/counterexamples.jsonl
        │                    · fingerprinted, deduped (a repeat bumps `count`)
        │                    · carries the shrunk input sequence that breaks it
        │                    · settles only when a LATER CAPTURE stops reporting it —
        │                      nobody's "I fixed it" closes anything
        ▼
   the loop:  falsified rule → refuses the commit (both bars) · staffs a priority-0 fix
              naming the repro → hands the repro to the fixer in the rework brief →
              refuses to buy a second repair pass against an unchanged set → NEEDS_OPERATOR.md
```

## The counterfactual lane: change one thing on purpose

The invariant lane asks *does the rule hold under random input?* This one asks *does this **cause**
produce this **effect** when I force it?* — the paper's fourth instrument (§3.1, "counterfactual
exploration, the construction of alternative worlds that could reveal latent causal mechanisms"), and
the cure it prescribes for a loop that only ever observes: without "controlled perturbation,
measurement, and recalibration" an agent "would therefore operate within a self-referential data
loop, potentially leading to epistemic drift" (§3.2).

Before this lane, every causal sentence the harness produced — "the score rises **because** eating
grows the snake", "raising gravity makes it harder" — was a model's prose believed by a model. Two
variables that always move together are indistinguishable from the screen. So the loop now builds the
alternative world the paper describes: the same play, twice, with one thing changed.

```
   docs/PRODUCTION.md               the plan's `causal_claims`, each already validated against
   "raising speed raises the          a closed vocabulary or refused at design time:
   score" (as data)                    property_effect · setting_effect · input_effect
                                     (refused: a claim that cannot fail, an observable that *is*
                                      the lever you moved, an intervention that changes nothing,
                                      an action only the editor has — `counterfactual-invalid`)
        │
        ▼
   godot_cli_perturb  ─►  templates/godot/gb_perturb.gd      ONE boot, TWO arms per claim
        │                · both arms run the **same** seeded schedule and the **same**
        │                  frozen RNG — the intervention is the only difference, or the
        │                  comparison is a story about noise
        │                · the claim's own action is excluded from the shared schedule, so
        │                  the control arm never presses the thing being tested
        │                · a `setting_effect` is applied BEFORE the scene is built (the
        │                  physics world is read as the tree comes into being); a
        │                  `property_effect` after the first processed frame (a node made in
        │                  `_ready()` does not exist before it)
        │                · the lever is **read back**: `before` / `immediate` / `effective`
        │                  come out of the engine, not out of the harness's hope
        ▼
   core/counterfactual.py     the ONLY judge — held · **refuted** · unevidenced · inconclusive
        │                    · a gauge that could not move is `inconclusive`, never `refuted`:
        │                      the game must not pay for an instrument nobody calibrated
        │                      (the same rule that quarantines a flaky judge in the spec lane)
        │                    · a fact the game never reported is `unevidenced`, never held
        │                    · `attribution()` answers §3.3's "which parameters and state
        │                      variables were most responsible" as data: responsive / inert /
        │                      unmeasured per observable, plus the minimal set that explains it
        ▼
   core/counterfactual.py     .gamebuilder/causal_claims.jsonl
        │                    · fingerprinted on (claim, kind, observable, intervention); a
        │                      repeat bumps `count`, it does not append a second copy
        │                    · settles **only** when a later captured experiment stops
        │                      reporting it — `inconclusive`/`unevidenced` neither open nor
        │                      close anything (absence is evidence in neither direction)
        ▼
   the loop:  falsified claim → refuses the commit (both bars) · staffs a priority-0 fix naming
              both arms and the seed → puts the attribution in the rework brief ("do not
              re-derive this") → refuses to buy a second repair pass against an unchanged set →
              NEEDS_OPERATOR.md
```

Three things this lane is not allowed to do, each asserted in `tests/test_counterfactual_lane.py`:

* **it may not pass a feature.** Like every other instrument here it can refuse, staff, brief and
  escalate; an explanation that *held* buys a commit nothing, because "my lever works" is not the
  question the quality bar asks;
* **it may not be skipped into silence.** QA holds `godot_cli_perturb`, the loop runs it itself when
  nobody did (`causal_probe_per_run`, billed to `supervisor:causal` with the boot count sampled from
  the GPU seat), and at the AAA bar a claim the design *promised* and nobody tested is a breach
  (`causal-claims-tested`) — while a design that stated nothing is told it has no explanation instead
  of being failed for one, because a wall nobody can climb is a bug report (rule 19);
* **it may not derive its own hypotheses.** `from_plan()` returns what the design *stated*. Inferring
  "gravity must drive the score" from a plan that mentions both is rule 18's invented work with a lab
  coat on: the boots get paid for and nobody owns the explanation being tested. New questions come from
  one place only — `core/abduction.py`, which proposes them from what an *instrument* recorded, never
  from prose (the next section).

The harness half is asserted against the real 4.7.2 binary in `tests/test_counterfactual_engine.py`,
whose fixture game has a real causal structure in it on purpose: one lever the game is genuinely wired
to (must HOLD), one it reads and then drops (must be REFUTED, with the read-back that proves the gauge
moved), a setting honoured at `_ready`, a button the control arm never presses, one fact it never
reports (must be UNEVIDENCED), and a property that does not exist (must be INCONCLUSIVE). That file has
already paid for itself twice: it caught a `String.get_string_from_file()` that made the harness refuse
to parse at all, and a settings-writer path that created a new input action without its `name=` prefix
— the tool reported "created input action 'boost'", Godot parsed no such action, and the game's
`is_action_just_pressed("boost")` was dead forever.

## The abductive lane: the loop asks its own next question

The three instruments above are all *answering* machines. The paper is blunt that a loop with only those
is not doing science: "Induction alone merely compresses the regularities already present in the data.
The deeper epistemic leap occurs with **abduction** — the generation of new, causally plausible
explanations — and with counterfactual exploration" (§3.1). It also names the two hard parts: a
hypothesis space is unbounded, so navigation needs "partial dovetailing … and bounded search heuristics
to avoid infinite regress while maintaining epistemic openness"; and the selection rule is economic —
assign each hypothesis "a posterior probability of correctness together with an associated cost of
validation" and "allocate experimental resources such that expected epistemic gain is maximized under
these constraints" (§3.3), preferring "the simplest explanatory mechanism consistent with evidence".

Until this lane existed, `gamebuilder` had exactly **none** of it. The causal questions ever asked were
the ones `docs/PRODUCTION.md` stated once, at the start of the session; when the design said nothing, so
did the loop, forever. The only way a new question appeared was a human typing it into the terminal.

```
   .gamebuilder/perturb/*.json      the instruments' own captures: which facts MOVED during a
   .gamebuilder/spec/*.json         seeded play (a series with two different values in it — the
        │                            game's own reports *and* the harness's node readings), and — from
        │                            the attribution table — which of them some lever has already been
        │                            shown to answer to
        ▼
   godot_project.scan_project       the inventory of what could be forced at all, read from the
        │                            project rather than imagined: scalar node properties in the
        │                            .tscn files, mapped input actions
        ▼                            · a lever must be *moved*, never set to what it already is
        │                              (`moved_value`: both arms identical is not an experiment)
        │                            · `quit`/`ui_*`/`builtin_*` are never proposed — the harness
        │                              cannot measure a run that ended
        ▼
   core/abduction.py                candidates, each priced the way §3.3 asks:
        │                            · gain — how many unexplained facts one boot speaks to
        │                            · complexity — a parsimony proxy for "what the hypothesis
        │                              posits" (node depth, name length): a proxy, documented
        │                              as one, monotone and deterministic
        │                            · posterior — Laplace counts from what the ledger actually
        │                              measured about that lever; `None` when nobody has, which
        │                              prints as `prior (unmeasured)`, never as a flattering 0
        │                            · cost — boots, and the whole proposal pass costs zero
        │                              (offline scan + JSON already on disk: no engine, no GPU
        │                              seat, no completion)
        ▼
   .gamebuilder/hypotheses.jsonl    queued, deduped on ONE question identity
        │                            (`counterfactual.question_fp`, shared by the design, the
        │                             ledger, the captures and the abductor — three spellings of
        │                             one lever are one question, `1.0` / `"1"` / `1`)
        ▼
   the loop: top candidate goes to `godot_cli_perturb` on the supervisor's account
             (`abduction_probe_per_run`, billed to `supervisor:hypothesis`, boot count
             sampled from the GPU seat, never answering an approval prompt); the queue is
             put in the rework brief so the fixer can make an unreported fact reportable
```

Four rules keep it from being a wish machine — the same four `core/generate.py` lives by, applied to
explanations instead of features:

* **no observation, no proposal.** With nothing unexplained the lane proposes **nothing** and says so
  (`nothing is unexplained: 2 measured fact(s) moved and every one of them already has a lever that
  answers to it`). A hypothesis invented to look busy is the failure AGENTS.md rule 18 refuses, and
  `test_nothing_unexplained_proposes_nothing` is the machine-checking it;
* **an answered question is never re-asked.** Dedupe runs over every question any capture asked — not
  only the refutations the causal ledger holds, because a question the engine answered `held` is
  somebody's expensive answer and re-queueing it buys the boot a second time;
* **a lever measured inert for a fact is not offered for it again** (CrashLoop's discipline: bounded
  repetition with a reason a person can read), while the same lever stays fair game for a *different*
  fact — the refusal is about one pair, not about the whole game;
* **a refutation earned against other bytes comes back** (§3.5: rejected hypotheses "acquire new
  explanatory relevance" when the configuration moves), marked `origin: revisited` with both
  fingerprints in its sentence. It comes back as a *question*: only a capture ever settles a claim, and
  `stale()` deliberately returns nothing when the current bytes are unknown — absence is not drift.

### The surviving model (`docs/MODEL.md`, `.gamebuilder/model.json`)

§3.5's outer loop is "where new data reshapes the theoretical framework that gave the data meaning",
and §3.3 says what is retained should be "algorithmically compact yet expressive — capable of reproducing
observed phenomena while enabling prediction". A counterexample in one ledger and a refutation in
another, each read once at one feature boundary, is not that: nothing accumulated, so a fixer could not
be told *these three levers are known to move the score, this one was measured inert, and nobody has ever
asked about `fuel`*.

So the loop now writes the model down, as a render (`core/model.py`) beside `docs/PRODUCTION.md` and
`docs/ART_BIBLE.md` — generated, never hand-written beside the data. It states what the game answers to,
what is measured inert, what could not be measured, **what it does not explain**, and what is queued but
untested — with every belief citing the artefact it came from and the bytes it was earned against. A
belief from an old capture is labelled *stale*, not deleted (the knowledge would vanish on any edit) and
not believed (it is about other bytes). No gate, bar, ledger or role scope reads it to decide anything:
it is what the instruments are aimed at, and `tests/test_abduction_lane.py` asserts that by import scan.

Proven against the real 4.7.2 binary in `tests/test_counterfactual_engine.py::AbductiveLoopEngineTests`,
which runs the whole outer loop: ask one question (gravity → `fall`, HELD), read what the capture leaves
unexplained, propose from the fixture's real `.tscn` and `project.godot`, put the top candidate to the
engine for real, and refuse to re-queue it afterwards. That file paid for itself the day it was written:
the first version of a candidate reached Godot as `input_effect` with no `text` and came back
`counterfactual-invalid` — perfectly well formed in every offline fixture, unrunnable against a real
engine, which is exactly the class of bug fixtures hide.

## The instrument half: the harness reads the node itself

Everything above had one hole you could drive a project through. Every *observable* — the `score`
a rule is about, the `fall` a claim predicts will rise — was whatever a `GBSpec.report(...)` call was
handed. The instrument that decides whether a rule held and whether a cause was real was therefore
reading a transcript written by the thing under test. A game could `report("score", 999)`, or mirror
the lever straight into the reporter, and collect green ticks for the trouble: observability theatre,
with a sha on it.

`templates/godot/gb_spec.gd` now carries a second sampler, and it is the one the game cannot speak
for. On every sampled frame the harness walks the live tree and reads the nodes' own stored scalars
(int/float/bool/short string) into a separate bag, keyed `Arena/Snake.score`, on both sides of every
arm of every experiment:

```
GB_RESULT {"kind":"spec", "values":{"score":[0,1,2]}, "observed":{"Arena/Snake.score":[0,1,9]}}
```

`values` is the game's account of itself. `observed` is what the instrument saw. They are never
merged — merging them would let a reporting call overwrite a reading, which is the exact confusion the
lane exists to detect — and `core/counterfactual.py` is still the only judge. Three rules fall out of
having two instruments for one name, and they are the judge's, not the harness's:

* **the reading beats the confession.** A claim whose observable a node holds is decided on the
  node's series, and the verdict says `observed via engine (Arena/Snake.score)` in the sentence a
  person reads, not only in the json. "The node said so" and "the game said so" may not look alike.
* **when they disagree, neither is believed.** Same arm, same name, two numbers ⇒ `inconclusive`,
  naming both readings. A lie is caught by comparing instruments, never by trusting the polite one —
  and a contradicted fact is *not* a refutation, because the game is not on trial for a gauge problem.
* **a game that says nothing can still be measured.** A project with no reporter, no contract and no
  events is no longer `unevidenced` by default: if the fact lives in a node property, the loop can
 intervene on a lever and read the answer off the tree. This is the strongest causal statement one
  GB10 can make about an undocumented game.

Three gates came out of this, all climbable and all named with the fix — and the same preference now
governs the *rule* lane, not only the causal one: `godot_cli_spec` hands the judge the sampled bag, so
`monotonic`, `conservation` and `forbidden_value` are decided on the node's own value when a node holds it.

| gate | bar | refuses |
|---|---|---|
| `observable-contradicted` | both | a claim the judge could not settle because the report and the node gave two answers |
| `observable-provenance` | `aaa` (note below) | an explanation that held on facts only the accused ever produced |
| `rules-observed` | `aaa` (note below) | a rule that passed with the game's transcript as its only witness |

A verdict that says nothing (`via: ""`) is **unknown**, not `game`: captures written before the sampler
existed, or rules whose subject is a list the scalar sampler cannot reach, are neither credited as
measured nor accused of being a confession. Absence is unknown here too — an old capture must not be
breached for a feature that never had the instrument.

The chip says `causal ✓ 3/3 · 1/3 node-measured` rather than printing the same green for a measured
run and a confessed one, `docs/MODEL.md` labels every belief `engine-sampled` / `game-sampled` /
`mixed-sampled`, and the sampler's own budget is a fact in the artefact (`observed_capped`) — a bag
that stopped covering nodes at 400 keys must never be able to answer *"nothing else holds that fact"*,
because that answer would be a verdict about the game built on the harness's memory ceiling.

Proven on the real 4.7.2 binary, in four shapes. Two in the causal lane: a project that reports
`volume_db = 500` every frame while the node sits at its default is refused both ways (neither HELD nor
REFUTED), and a project with no recorder at all still yields a HELD claim read off the node. Two in the
rule lane: a game that reports a `volume_db` which only climbs while the player node's own value resets
every third jump cannot buy a `pass` (the pair is refused, both readings named), and the same defect with
the recorder unhooked is **falsified** from the node alone — `unevidenced` would have meant the loop
learned nothing; `fail` means the box caught the game breaking a promise nobody helped it check.

The spec capture now stores its samples (`sampled`) beside its verdicts for exactly that reason: a
verdict says what was decided, the series says what was seen, and `core/abduction.py` reads the second.

## The loop's beliefs have a provenance

A good instrument is not enough. The same paper that supplied the diagram above names what happens to a
closed loop that owns one: it keeps reasoning on its own earlier measurements, which is a
*self-referential data loop* that drifts, and the cure is measurement and **recalibration**. Four
mechanisms, all cheap offline, all able to refuse and none able to approve:

```
   BEFORE the box runs            AFTER the box answers            WHEN the bytes move
   -----------------              ---------------------            -------------------
   core/protocol.py               core/counterexamples.py          core/gaps.py + broker.py
   .gamebuilder/                  .gamebuilder/                    Gap.settled_fp  <- ExecResult
     protocols.jsonl                counterexamples.jsonl              .subject_fp
                                                                    GapLedger.recalibrate(current_fp)
     scene, rule fingerprints,     same protocol + same bytes       once per fingerprint:
     trials, frames, seed,         + same seed answering             a claim earned on other bytes
     actions, deep_shrink            twice?                            is re-asked, not remembered
   fingerprint EXCLUDES the                                          (a claim with no recorded fp
     project bytes --            yes -> fault against the BOX         is unknown, never drifted)
   otherwise every edit           |      quarantine the oracle       bounded per pass, and the
   would licence a fresh          |      counterexample STAYS open   remainder is said
   weaker experiment             no -> record the observation
   -----------------                (unevidenced is absence,
   a rerun may WIDEN it             not a disagreement)
   (add a rule) and may            |
   not weaken it: drop a           v
   rule, shrink trials/frames,   quarantined oracles feed Broker.pick():
   or turn the shrinker off        the claim waits, named as a broken
   -> kind=protocol-drift,         instrument -- a gap is never benched
   refused BEFORE the seat         by a calendar, and the quarantine
   is spent                        itself expires (QUARANTINE_MAX_S /
                                  QUARANTINE_HEALSEC)
```

The capture then carries `protocol` / `protocol_registered` / `agreed`, and a capture that is not the
agreed experiment is read as *no capture at all* (`spec_ran: false`, "is not the pre-registered
experiment") rather than as a green tick with an asterisk.

Selection got the same treatment: `Broker.gain()` ranks a claim by how much open work settling it would
unblock, how rarely it has been probed and whether it sits on the spine -- but **only to break a tie
inside one cost tier**. The box, not the ranking, decides what may start now; a free claim always runs
before an expensive one whatever the estimate says.

One deliberate limitation, because the honest version of a mechanism is worth more than the impressive
one: the *inconsistent* state has exactly one caller -- the offline scanner claiming every `res://`
resolves while **this feature's captured** engine log says `Cannot open res://...`. The reverse pair
(scanner broken, engine green) is documented normal behaviour: an unreferenced `.tscn` with a missing
`[ext_resource]` exits 0, which is why the scanner exists at all. Filing that pair as a contradiction
would teach the loop to distrust an instrument that is working, so the guard is mutation-checked --
delete it and a test dies.

## A cause has to survive being asked twice

`held` used to mean "one seeded play agreed". That is one roll of the dice: a claim about this box's
physics that survives seed 9 and would not survive seed 10 was invisible, and both `docs/MODEL.md` and the
`aaa` bar believed it. §3.5's recalibration requires asking again, so the loop asks — and now reports
honestly when the answer does not come back the same.

`counterfactual.repeatability()` folds every capture under `.gamebuilder/perturb/` into a table keyed by
question, grouped by experiment (scene, frames, registered protocol) and then by seed. Three answers, three
owners:

| what happened | what it means | what the loop does |
|---|---|---|
| same experiment, same bytes, **same seed**, two answers | the **gauge** contradicts itself | charged to the box, never to the game; claim unbelieved |
| same experiment, **different seeds**, two answers | the explanation is schedule-dependent | leaves the believed column, listed under *Answers that did not repeat*, breaches `causal-claims-repeatable` |
| asked once | **unknown** | says "nobody has asked it twice", never a tick |

Two things had to be true for that to be more than a table. **Captures are keyed by seed**
(`main-<questions>-s9.json`): two runs of one question set under one seed share a file, because a
recalibration is not a pile of near-duplicates, while a different seed is a second sample and keeps its own —
before this, the second run overwrote the first and seed-sensitivity was unmeasurable *by construction*.
And comparison across protocols is refused: widening an experiment is a different question, and reporting
its disagreement as "flaky" would call an enlargement a lie.

The engine test for all of it boots the real 4.7.2 binary, asks the same question twice under one seed (one
sample — not proof), then under a second seed (two samples), and finally checks that the model card will not
believe the claim when the table says it did not repeat.

## Somebody has to pay to ask twice

A cause that holds on one seed is an anecdote, and rule 26 says so — but nothing was **buying** the second
seed. Three lanes each had their own boot budget (`causal_probe_per_run`, `abduction_probe_per_run`, QA's
own pass) and nothing compared them, so a run could spend its one permitted probe on a fresh curiosity while
the falsified rule that blocks the commit bar at both levels sat unmeasured. §3.3 of the paper states the
missing piece directly: allocate experimental resources so expected epistemic gain is maximised under the
cost constraints. `core/agenda.py` is that allocation.

Each candidate is `(gain, cost tier, the instrument that can settle it)`, and only the artefacts on disk
propose them:

| the loop noticed | what it buys | gain |
|---|---|---|
| a falsified rule, still open, and the bytes changed since | rerun the spec harness so the refutation can be settled | 3.0 — it breaches the bar at both levels |
| a cause believed on **one** sample | the same experiment under a different seed | 2.0 when the bar leans on causal evidence |
| a queued question nobody has asked | probe it, widened onto the registered experiment | ≤ 1.2, capped so curiosity never outranks a belief |

Those gains are not folklore. `Agenda.reconcile()` reads the artefacts after the fact and books every spend
against what the bytes actually said — a re-ask is credited only if a capture *newer than the boot* made the
claim repeat (and being told it is flaky counts too, since that stops a false belief), a rerun only if the
refutation closed *after* we paid, a probe only if the engine *answered* rather than merely heard the
question. Under three outcomes observed, the prior stands and says so; above it, `gain = base × (0.5 + rate)`,
and the sentence carrying the number (`0/4 of the boots bought for close-counterexample moved a belief`) goes
to the terminal, the journal and the closing cost block, where `3 bought silence` is impossible to hide. The
tool's own `ok` never enters the tally — a pass that reported success and settled nothing is a wasted boot.

The ordering rules are the point, not the numbers: **tier first, gain only breaks ties** (free work is never
preempted by heavy work, and `SparkPlan` at the moment of decision says whether an engine pass may start —
a refusal names `MemAvailable`, because a bare "no" just gets retried). **Bounded repetition**: two spends on
one target is a CrashLoop, the third is refused with a persisted reason; and a rerun against *unchanged
bytes* is refused outright — the same experiment is not a second opinion. **A gauge that contradicts itself
buys nothing**: same bytes + same seed + two answers parks causal spend for a bounded, expiring window, while
the fault stays on disk for a person.

It spends and never adjudicates. An import scan keeps every gate, ledger and chip from reading `agenda` and
the lane sits outside the commit veto — a bug in a ranking function must not be a way to stop shipping. The
closing cost block prints `agenda 3 measurement(s) bought by the supervisor (close-counterexample×2 ·
reask-cause×1)` and, when the gauge is parked, says so instead of letting the causal gates look quietly
satisfied.

The engine test for it is the one that matters: take the item the offline table chose, hand it to the real
4.7.2 binary with its own scene/frame/claim bytes, and check that the engine accepts it rather than answering
`protocol-drift` — then check belief actually moved, in `docs/MODEL.md`.

## A run that lasts a day does not fill the box

Every ledger here is bounded — lessons prune stale entries, counterexamples cap their records, the run
journal drops torn lines. The engine **captures** were the exception, and making a causal claim provable
twice made it worse on purpose: captures are keyed by scene *and seed*, so re-asking a question under a
new seed writes a new file. Measured before the fix: one question set, six seeds, **7 files and 501 KiB**
— all of it re-read by `harvest`, `repeatability` and the abductor on every following feature.

`core/artefacts.py` bounds it, called by the lane that writes rather than by a sweeper. The interesting
part is what it is *not* allowed to delete: the evidence gate, the causal ledger and the model card all
re-read the bytes behind a claim, so a pruner that ate one would produce a refusal indistinguishable from
the box having lost the evidence. So protection is a scan of every `.json` mention in every ledger, not a
list of known fields — deliberately over-broad, because keeping a file that could have gone costs a
kilobyte and deleting a believed one costs a feature. `.gamebuilder/perturb/claims.json` (the lane's own
*input*) is never capture material either; eating it would quietly un-ask every question the design
promised.

`godot.capture_keep` (default 24) is the knob, and every drop names itself: the count, the directory, and
the knob to raise. Past a sanity ceiling it refuses to delete anything at all and says prune by hand —
bulk deletion is not a mistake a loop gets to make on its second guess.

| check | what it proves |
|---|---|
| six seeds, one question set | the directory never exceeds the cap, per write |
| a capture cited by `causal_claims.jsonl` | survives, over the cap, and says it was kept regardless |
| an uncited old capture | goes — the bound has to bite, or it is decoration |
| `..`, a symlink, a missing directory | refused / not followed / reported as an absence, never as `0 files` |
| the real 4.7.2 binary | the same, with captures produced by real boots (`engine=41, seat=38` billed) |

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
the scene/system/input architecture, the milestone order with acceptance criteria and a verifier per
milestone, **the rules the game must obey** (`core/invariants.py` — see *The invariant lane*: a
rule no instrument can falsify is refused at design time, so a plan cannot smuggle "the logic is
correct" into a gate), and **what the design claims causes what** (`core/counterfactual.py` — see *The
counterfactual lane*: a claim whose observable *is* the lever it moves is refused the same way, so
"raising the lever raises the lever" cannot become evidence). It is one strict-schema call whose answer is validated field by field, and a field
that no instrument can fail is **refused** (`plan-invalid`, naming the field) rather than softened:
"cinematic and AAA" cannot be checked, so it cannot be a target. Every number in the plan has an
existing instrument attached to it — the quality bar, the asset audit, the instrumented playtest, the
licence allowlist, the parsed `[input]` section, the acceptance lane.

The rules are the newest part, and the one that changed the shape of "it works": logic used to be
the only quality the loop could *describe* rather than measure. Per milestone it states things like
"score never decreases", "the snake's segments are never doubled up", "death follows a wall hit
within 240 frames", and the loop then plays the game with seeded random input to try to break them.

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
box); run validate/test/screenshot gates; **falsify the game's own logic rules on seeded, shrunk,
reproducible play** (`godot_cli_spec` + the counterexample ledger); generate parametric assets
through headless sculta; keep provenance for every asset; commit milestones with evidence; run
unattended for days as a scoped team that refuses to ship what it cannot prove; and stop, loudly,
when it is going in circles — into a file a person reads, not into a halt nobody explained.

**Won't:** ship AAA scope on one node. AAA is hundreds of people, licensed middleware and petabytes
of hand-authored art; what this delivers is a complete small-scope game built with AAA *technique*
hygiene — PBR with baked maps, compressed textures, R128 audio, perf budgets as tests, deterministic
verification, asset provenance. The AAA *bar* is measured and reported (`--bar aaa`), and the parts
still missing are itemised in `TODO.md` (M-AAA-2027) rather than waved at.

Nor will it certify its own claims. The loop can refuse a commit, staff a fix, hand the fixer a repro
and escalate to you; it cannot mark its own work correct. When `--bar aaa` asks for a rule to be
measured and no instrument has measured it, the answer is `unevidenced`, and `unevidenced` is a
breach — never a tick that nobody looked at.

## Verification model

```
Observe → Plan → Act → Verify → (refuse | commit)
                    │            │
                    │            ├─ godot_cli_validate    (script-coverage lint + headless boot)
                    │            ├─ godot_cli_test        (GB_RESULT tally; 0 tests ≠ green)
                    │            ├─ godot_cli_spec        (rules falsified on seeded play)
                    │            ├─ godot_cli_perturb     (two arms per claim: causes, not co-occurrence)
                    │            ├─ godot_cli_playtest    (feel measured from pumped frames)
                    │            ├─ godot_cli_profile     (fps / frame-time / draw calls)
                    │            ├─ godot_cli_screenshot  (xvfb + GL, a real PNG)
                    │            ├─ godot_cli_environment (light read back from the saved file)
                    │            ├─ assets_audit /        (triangles, PBR maps, licences, receipts)
                    │            │  assets_library
                    │            └─ vision_inspect        (critique of those exact pixels, sha-bound)
                    └─ batch your edits, then ONE verify pass
```

A milestone needs a verdict from a verify tool captured **in the same session**, and the reviewer's
consent is a strict-JSON answer, not a tone: a dead endpoint, an exception or prose instead of JSON
leaves the review *refused*, never `approve`. `godot_cli_test` is the author's inner loop and QA's
capture — an author's own green reaches neither the bar nor the ledger.

The circuit breaker stops a *session* after the same failure twice and writes the diagnostic to
`docs/ERRORS.md`; the cross-session memory of "this was already asked" is the livelock ledger plus the
counterexample ledger (see *The closed loop* above). Neither can approve anything, and the stuck
ladder's `decide()` has no `stop` answer for any signal shape — a person stops the run.

### Undo a feature (`git_checkpoint` / `git_rollback`, the `--rollback-on-fail` lane)

```
  checkpoint cp-000002 4f9c1ab23 — 118 files            ← git_checkpoint (Tier.WRITE)
  restored cp-000002 — 118 files, 4 newer files left in place
  the state before this rollback is cp-000003            ← the revert is itself undoable
```

These are **agent tools and a loop lane**, not verbs you type (see *Where the other 23 commands
went*): the loop checkpoints before each feature, `--rollback-on-fail` reverts on QA's captured
non-zero engine exit, and a human drives the same lane through the agent. This is the case
`git stash` cannot cover: untracked files — new scripts, downloaded assets — are exactly what a bad
agent run leaves behind, and exactly what a checkpoint must keep. The checkpoint is built in a
scratch git index, so your index and HEAD are never touched; rollback uses `git read-tree -u --reset`
because `reset --hard` and `clean -fd` are guard-blocked and that block must not be walkable around. Only
a *recorded* id can be restored, files created after the checkpoint are reported rather than deleted, and
`.gamebuilder/**` (evidence ledger, checkpoint registry, engine logs) is neither snapshot material nor
deletion material. `autodiscovery --rollback-on-fail` wires it into the loop — and reverts only on
QA's captured non-zero engine exit; a feature that merely failed to prove itself keeps its work, because
"we could not check" and "it is broken" are different facts.

### The ledger: claims are written down, then checked

What is trusted is a string the model typed, so it is never the only source. At the moment an
engine pass returns, the Agent hashes the log that pass just wrote and appends a record to
`.gamebuilder/evidence.jsonl`; the factory may not commit until those artefacts exist, hash, and
still say what the pass said, and the commit carries `Evidence-Id:` beside `Verified-by:`.

The audit lane reads those receipts — `evidence(action="list")` for the last few claims, `evidence
(action="verify")` to re-hash every artefact behind them, `acceptance(feature=…)` for the criteria the
plan set and what answered them. None of those are things you type any more: the terminal shows the
same facts in the live line and the closing cost block — which now also prints
`questions  N queued, M asked — the loop's own, from measured absences`, because a hypothesis the
supervisor booted the engine to test is a cost an operator could previously only find with `jq` —
and `.gamebuilder/runlog/*.jsonl` is what a supervising process reads.

Four ways a milestone used to lie are now refusals that name themselves: nothing on disk behind
"tests pass"; a log path the pass only claimed to write; a log edited or deleted after capture;
and a non-zero exit code wearing a green tally as a costume. Records are appended, never edited —
the sha is bound by a second line — because an audit trail you can rewrite in place is a rumour.

## Engine status on this host

| Lane | State |
|---|---|
| Godot 4 (headless) | **working** — validate / tests / profile / screenshot verified on GB10, incl. `--headless --quit` false-green fix |
| ~~Unity~~ | **removed** — no official Linux **arm64** Editor, no fake in `tests/fakes`, nothing on this box could verify it; a lane nobody can fail is not a capability (git history has the driver) |
| ~~Blender~~ | **replaced by sculta** — blender.org shipped no linux-arm64 build; sculta (`forma`) is a pure-Rust CLI with static musl binaries for both architectures, sha256-pinned (`make toolchain`) |
| MCP live bridges | implemented (stdio + streamable HTTP), used only when the app is running and the project is trusted |

## Tests

```bash
make test                                              # 2400 tests, no endpoint needed, ~4 min
make test-serial                                       # the same suite in one process, ~4½ min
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
`GB_BASE_URL`, `GB_MODEL`, `GODOT_BIN`, `GODOT_PROJECT`, `GB_UNITY_EDITOR`, `GB_SCULTA`/`GB_FORMA`,
`HOST_RESERVE_GIB`, `GB_ALLOW_SHELL=1`, `GB_MAX_TURNS`. Defaults are the values verified on
this machine: `http://127.0.0.1:8888/v1`, `Qwen4-35B-FP8`, 524 288-token window,
4 concurrent sequences, 26 GiB host reservation.

## Reference

Zenil, H., Tegnér, J., Abrahão, F. S., Lavin, A., Kumar, V., Frey, J. G., Weller, A., et al. (2026).
**The future of fundamental science led by generative closed-loop artificial intelligence**.
*Frontiers in Artificial Intelligence*, 9:1678539.
doi:[10.3389/frai.2026.1678539](https://doi.org/10.3389/frai.2026.1678539) ·
[PMCID PMC12932417](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC12932417/) · open access (CC-BY).

This harness is that paper's argument applied to game development. Its diagnosis is the one this
README keeps returning to: a closed loop stops being worth anything when *the model that generated a
claim is also the model that grades it* — "the same AI that generates a hypothesis may also judge its
success, potentially collapsing the distinction between theory and experiment". Its prescription is
the shape of the code above: **multi-level validation** (a captured engine pass, then a review bound
to those bytes, then a bar that refuses on absence), **graded autonomy** (the loop may build,
measure, refuse and escalate; a person commits, pushes and stops the run), **neurosymbolic
scaffolds** (a closed vocabulary of falsifiable invariants instead of prose about logic), and
**plurality against recursive bias** (an unpoliced rule is a named gap, an unreported fact is
`unevidenced`, and absence is never allowed to become a pass).

The lane above is the same argument applied to the one claim the earlier lanes could only take on
faith. §3.1 lists four instruments — deduction, induction, **abduction** and **counterfactual
reasoning** — and this harness had three of them: a captured pass (deduction), a playtest that
generalises from many runs (induction), a reviewer proposing diagnoses (abduction). The fourth was
missing, and §3.3 names the cost of missing it: a learner that only fits observations "does not learn
which parameters and state variables were most responsible". `godot_cli_perturb` +
`core/counterfactual.attribution()` are that instrument — the loop now intervenes, and is told which
lever the observable actually answers to.

The reviewer's proposals were, though, the only *abduction* in the system: hypotheses handed to the loop
by a model, in prose, judged by a model. `core/abduction.py` is the instrument proper — candidates built
from an inventory the offline scan read and an absence an instrument recorded, ranked by the paper's own
economic rule (posterior + cost, expected gain maximised under the box's constraints, simplicity as the
tie-break), queued in a ledger, priced on the feed, and answered by the two-arm experiment rather than by
anyone's opinion. `core/model.py` closes §3.5's outer loop, the part that makes it discovery rather than
data analysis: the surviving model is written down, cites the captures it was earned from, and keeps an
explicit list of what it still cannot explain — while a refutation from before the last edit comes back
as a question instead of being either trusted or forgotten.

The card also *reduces*, which is §3.3's model-selection half: `counterfactual.attribution()` reports which
levers are actually responsible, and `docs/MODEL.md` now keeps the smallest set that reproduces what was
measured while listing the redundant causes as *kept, not needed*. It never reduces where nothing was
compared — a lone measured cause is reported as **not reduced**, because printing it as "minimal" would claim
a comparison nobody ran — and when rule 26 strips a fact of every believed cause, the fact appears under a
*gaps* line instead of quietly disappearing from the document.

One more instrument came out of the same paragraph. `attribution()` only ever asked *"does this lever move
this fact"*, so a **shared hidden variable** was invisible: three observables driven by one mechanism looked
like three unrelated beliefs. `counterfactual.covary()` now reads the frame-aligned series the captures
already hold and says which pairs changed within a frame of each other — `coupled` demands two distinct
paired changes, one coincidence is only a hint, one side never moving is explicitly **not** called
independence, and a pair sampled for too few frames refuses to be read at all (short runs are not summed
into a long one). When a lever is already measured to move one of a coupled pair, the abductor promotes "the
same lever causes the other" to the top of the queue with that measurement as its reason — the same boot,
the same claim, a far better motive — and `docs/MODEL.md` keeps the pair in the reduction section so nobody
reduces two facts into two causes without noticing they were one.

And because a loop that only ever re-probes what already answers looks healthy from the inside, the run now
reports **what it looked at**: how many of the forceable levers have ever been forced, which observables were
sampled, how many seeds and scenes were used. Twelve boots on one node property, nine captures on one seed,
or twenty hours on the scene that already works each get one line while the run is still going, with the count
in it so you can check it against the artefacts — and nothing at all is said when the project is too young for
the question, when the denominator is missing, or when the loop genuinely spread out. It records that sentence
and never acts on it: no gate, bar, ledger or role scope reads it, and it cannot queue work, because "you have
not looked at the rest of the game" is an observation, not a task with an instrument.

It also does one quiet piece of pruning: when the allocator has two measurements to choose between at the
same price and the same measured payoff, it asks about the part of the game it has not been forcing. That is a
tie-break, never a bonus — payoff still decides, the tier still decides, and if nothing has been measured the
order is exactly what it always was — because buying an engine boot for novelty is the failure the cost
constraint exists to prevent. The feed says when it happened (`1 sent to fresher ground`).

One asymmetry was still open, and it is the classic experimental-design rule: every experiment needs a
**positive control**. The judge has always refused to blame the game for "nothing changed" when the lever
could not move — but it was crediting the mirror image. A fact the game reports every frame and never once
changes ("the hud build number does not depend on gravity") came back *held*, because nothing differed
between the arms; so did the opposite claim come back *refuted*. Both answers were free, from a gauge that
had never produced more than one value. Now a verdict that rests on *no difference* requires the instrument
to have emitted at least two somewhere in the capture — per instrument, never borrowed across the game's
confession and the node's reading — and the answer is `inconclusive`, naming the control that was missing.
A verdict that *did* see a difference is its own proof of sensitivity and is untouched. And because the
missing control is a flaw in the loop's experiment rather than in the game, it is charged as an untested
explanation (a note below the AAA bar, a breach at it) and never as a falsification, which would have
vetoed the commit.

One instrument was still missing from §3.3's controlled perturbation, and it is the one that changes a
conclusion rather than sharpening one: the loop could only ever move **one** variable. For most
mechanisms that is merely weaker; for one class it is flatly wrong. If a combo only counts while the
charge **and** the dash are both on, then each lever tested alone reports a flat zero, the claim is
refused, both levers are dropped from the model as "not a cause", and the reduction that follows looks
like parsimony. So a `factorial_effect` claim names two levers and the harness plays the scene **four
times in one boot** — untouched, A, B, both — under one seed and one input schedule, then reports what
the pair did that neither half did: *synergy* (only the pair moved it), *cancel* (each half did, together
they did not), *carried* (one lever is the cause, the pair added nothing), *additive*. The claim is judged
on the paired arm exactly as any other claim is, so a pair cannot launder a verdict; the model card gains
a `**pair**` row saying these two may not be reduced apart, and the reduction's own notes carry the same
sentence. Writing it as one lever does not even get to accuse — the observable never leaves one value, so
rule 30 returns `inconclusive` and names the missing control.

That same section also asks *which* variables are responsible **across time scales**, and the lane had
only ever asked *whether*: comparing extremes means a fact still climbing at the last sampled frame looks
identical to a dead one. So a correct game could be refused a commit — "this lever is not a cause" is a
falsification, and falsifications block at both quality bars — because of the length of the loop's own
`frames` argument. Now an accusation is withheld when the arm's own samples say the measurement was cut
short: the last four steps each moving the right way, and at that end-rate the threshold reachable within
a bounded extension. Everything else stays refuted and is called inert — *"still moving" at a rate that
would need ten thousand frames is no effect* — and the counter that rises 0.01 per frame is `inconclusive`
at 42 frames, `held` at 60, on the same bytes and the same seed.

And §3.5's *larger* loop — the one the feature pipeline structurally lacks — now has a door. A causal
hypothesis that was refuted once used to stay buried for the life of the project, because nothing ever
asked it again. The allocator may now buy **one** re-ask per hypothesis per set of bytes, and only when
two things are true on disk: the fact it was about still has no explanation at all, and the code it was
refuted against no longer exists. Same bytes, and the answer is a refusal — *"that would be a
recalibration of an answer we already have"*. The re-asked question is the registered one, byte for byte,
and if the rejection survives the new bytes the boot is booked as buying nothing, so the ranking learns
rather than keeps trying.

§2.4 also asks the loop to keep its own timesheet — `T = T_obs + T_hyp + T_exp + T_eval + T_int`, plus a
coordination term `C_int` for the human in the loop — because the paper's open question is empirical:
*when does automation stop accelerating?* The loop billed roles and features but could not say which
phase its minutes went to. It can now: the closing cost block prints `observe / hypothesise / construct /
experiment / evaluate / integrate` (the paper's five plus construction, declared rather than smuggled in),
names the dominant one, and says how long the operator's steering notes took to be heard. A boot is
charged to the tool that took the GPU seat rather than to the session that called it; an unmapped tool
calls the table stale instead of inflating a phase; and the paper's own question — is the human worth
having in the loop? — is refused until five features have run, because an n of two is a story.

What the lane pointedly does **not** claim: that its ranking is probabilistic (the posterior is a Laplace
count over a handful of measurements, and the parsimony figure is a description-length proxy, both
labelled as such in the code), or that any of it is believed. Every number in `hypotheses.jsonl` is a
question with a price on it, and the only thing that converts one into knowledge is a capture.

Where this repo goes further than the paper — the anti-stuck ladder, the livelock ledger, the
counterexample ledger with a repro that reproduces, the two-arm counterfactual experiment — is credited
in `AGENTS.md` beside the invariants they are asserted by.

The second pass over it landed four more mechanisms (*The loop's beliefs have a provenance*), each tied to
a finding rather than to a mood: an agent reasoning on its own earlier measurements sits in a
"self-referential data loop" whose only antidote is *measurement and recalibration* (so settled claims
carry the bytes they were earned against, and move back into the queue when those bytes change); Figure 3
sorts background knowledge into positive / negative / **inconsistent** / **irreproducible**, so a judge
that answers two different ways under one protocol is quarantined as a broken instrument instead of
being believed on average; experiment selection should maximise expected epistemic gain under cost
constraints, which here is a tie-break inside a cost tier and never a licence to run an unaffordable
boot; and an experiment may not be redesigned after seeing its result, which is why the protocol is
registered before the box is paid and widening is allowed while weakening is refused.

The paper's warning about human–AI hybridisation is the reason `TODO.md` still carries an open item rather
than a claim: across 140 radiologists and 15 chest X-ray tasks, AI help helped some and *hurt* others, and
in mammography expert accuracy fell from **82% to 45.5%** when the cue was misleading. "Collaboration"
is not a design decision; feedback, interpretability and calibration are. Our reviewer and QA surfaces are
agreeable prose written by the same class of model, so nothing here asserts that the operator is being
helped — only that every claim they read is backed by an artefact they can go and hash.

