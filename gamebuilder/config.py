"""Layered configuration.

Precedence (lowest -> highest):
    built-in defaults  <  ~/.config/gamebuilder/config.json  <  ././.gamebuilder/config.json
    <  --config FILE   <  environment variables              <  explicit CLI overrides

Environment variables accept two prefixes, ``GAMERBUILDER_`` and the short ``GB_``,
plus the two operational names used by the serving stack itself
(``HOST_RESERVE_GIB``, ``MAX_NUM_SEQS``) so the harness can be launched from the same
shell profile that boots vLLM.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


# --------------------------------------------------------------------------- #
# sections
# --------------------------------------------------------------------------- #
@dataclass
class LLMConfig:
    """OpenAI-compatible endpoint settings for the co-tenant inference server."""

    base_url: str = "http://127.0.0.1:8888/v1"
    model: str = "Qwen4-35B-FP8"
    api_key: str = ""                       # optional bearer token
    api_key_env: str = "GAMERBUILDER_API_KEY"

    # Serving contract: native context of the deployed model (measured from the endpoint's
    # /v1/models: max_model_len 524288 for Qwen4-35B-FP8 on this box).
    context_tokens: int = 524_288
    max_completion_tokens: int = 8_192
    temperature: float = 0.6
    top_p: float | None = None
    top_k: int | None = None
    presence_penalty: float = 0.0
    frequency_penalty: float = 0.0
    seed: int | None = None

    # Reasoning control. Verified on this host:
    #   chat_template_kwargs.enable_thinking=False -> 0 reasoning_tokens, 0.3s
    #   enable_thinking=True                       -> 38 reasoning_tokens, 1.5s
    enable_thinking: bool = True
    # How to express the toggle on the wire. Some builds want chat_template_kwargs,
    # some a top-level enable_thinking, some neither. `auto` sends both.
    thinking_style: str = "auto"            # auto | chat_template_kwargs | enable_thinking | none

    # The server on this box is tensorfold-native, started with --parallel 16, so it will accept
    # 16 concurrent streams. The client stays at 4 on purpose: this box is shared with the engine
    # passes and the VLM review, and 4 is the harness's load-bearing invariant (AGENTS.md) — a
    # faster inference server is not a reason to hold more of the one GB10 at once.
    max_concurrency: int = 4

    request_timeout_s: float = 300.0
    first_token_timeout_s: float = 120.0
    #: Ceiling on the silence *between* useful SSE events, once the stream is open. The socket
    #: timeout above only fires when nothing at all arrives; a server that keeps the connection warm
    #: with `: keep-alive` comments (or empty `data:` objects) resets it forever, and the live run
    #: sat in that state for 742 s and 900 s with nothing on the screen but `… waiting for first
    #: token`. Bounded, retried, and named — not waited out.
    idle_event_timeout_s: float = 150.0
    max_retries: int = 4
    retry_base_delay_s: float = 0.75
    retry_max_delay_s: float = 20.0


@dataclass
class ContextConfig:
    """Token budget + automatic compaction policy."""

    trigger_ratio: float = 0.70            # spec: compact at 70% prompt utilisation
    # Keep this much recent tail verbatim across a compaction (mirrors pi's keepRecentTokens).
    keep_recent_tokens: int = 24_000
    # Headroom reserved for the next assistant turn + tool schemas.
    reserve_tokens: int = 32_000
    # Rough chars->tokens divisor for the local estimator; self-calibrated at runtime
    # against server-reported usage (no tiktoken on this host).
    chars_per_token: float = 3.4
    summary_max_tokens: int = 2_048
    max_tool_result_chars: int = 28_000    # truncate fat tool results before storage
    max_file_read_chars: int = 120_000


@dataclass
class HostSafetyConfig:
    """The reason this harness exists on a co-tenant box.

    GB10 unified memory does **not** OOM-kill gracefully; it hangs. Every heavyweight
    spawn therefore passes admission control against these numbers.
    """

    reserve_gib: float = 26.0              # HOST_RESERVE_GIB from the serving stack
    warn_gib: float = 12.0                 # spec: keep MemAvailable >= 10-12 GiB
    critical_gib: float = 10.0             # pause non-critical work below this
    emergency_gib: float = 6.0             # refuse to spawn anything at all
    poll_interval_s: float = 1.0
    # GPU admission (M-GPU): one GB10 serves inference, VLM frame reviews and the
    # running game. (The sculta asset lane is CPU-only and never takes the seat — it
    # never touches the GPU.) A heavy device pass waits this long for the device to be
    # quiet before it is refused — bounded, because a gate that hangs is worse than a
    # gate that says no.
    gpu_admission: bool = True
    gpu_wait_s: float = 45.0
    # Per-child address-space/data caps (GiB). 0 = unlimited. The sculta binary is a
    # ~1.7 MB statically-linked Rust executable (measured peak RSS ~13 MB), so the cap
    # is small; `data` does the bounding either way.
    sculta_as_cap_gib: float = 4.0
    shell_as_cap_gib: float = 8.0
    # Kill the whole process group if it exceeds this much wall-clock time.
    hard_timeout_s: float = 1_800.0
    stdout_tail_bytes: int = 200_000
    max_output_bytes: int = 8_000_000
    # GPU utilisation sampling (nvidia-smi is cheap but not free; cache it).
    gpu_poll_interval_s: float = 5.0


    extra_args: list[str] = field(default_factory=list)


@dataclass
class ScultaConfig:
    """The asset lane's engine: sculta (github.com/wrong-nebula/sculta, binary `forma`).

    Pure-Rust, statically linked, CPU-only: a beveled boolean-cut PBR prop exports to
    a real GLB in ~2 ms at ~13 MB peak RSS (measured on this box, v0.4.6 aarch64).
    There is no `samples` knob — that was EEVEE headless GPU work, and this lane has
    no GPU work at all.
    """

    binary: str = ""                       # empty -> probe
    project_dir: str = ""                  # where generated pipe scripts live
    timeout_s: float = 120.0               # eval is milliseconds; this is a generous ceiling
    extra_args: list[str] = field(default_factory=list)


@dataclass
class GodotConfig:
    """Godot is the primary engine lane: official arm64 builds, real `--headless`, no licensing."""

    binary: str = ""                       # empty -> auto-detect (PATH, ~/.local/bin, bounded ~ search)
    project_path: str = ""                 # empty -> auto-detect from the workspace
    #: The GL/`xvfb-run` wrapper for passes that need a display (screenshots). It used to live on
    #: the deleted Unity section, which the Godot lane read across — a lane reaching through a
    #: neighbouring engine's config is how removing one breaks the other.
    xvfb_path: str = "xvfb-run"
    validate_timeout_s: float = 180.0
    import_timeout_s: float = 300.0
    test_timeout_s: float = 300.0
    smoke_timeout_s: float = 150.0
    export_timeout_s: float = 900.0
    renderer: str = "mobile"
    #: How many captures each engine lane directory keeps on disk (`spec`, `perturb`, `playtest`).
    #: Captures are keyed by scene *and seed*, so a re-ask under a new seed writes a new file rather
    #: than overwriting — the pile is real (measured: one question set, six seeds, 501 KiB) and every
    #: byte of it is re-read per feature by `harvest`, `repeatability` and `observations`. Pruning is
    #: oldest-first and never deletes a file a ledger still cites (`core/artefacts.py`); negative keeps
    #: everything, which is what an operator auditing a stuck run should do rather than by hand-copying.
    capture_keep: int = 24
    # Perf budgets are assertions, not decoration: a milestone may not commit while breached.
    min_fps: float = 55.0
    perf_budget_max: dict[str, float] = field(default_factory=lambda: {
        "FrameTime": 20.0,                 # ms average frame time
        "DrawCallsPrimitives": 400_000.0,  # primitives rendered / frame
        "ObjectCount": 200_000.0,
        "StaticMemory": 1_200_000_000.0,
    })


@dataclass
class AssetLibraryConfig:
    """The open asset toolbox (50k+ open-licence models/sprites/materials/audio).

    Nothing here is a binary: the lane is one documented public REST API plus content-addressed CDN
    files, so the knobs are *policy* knobs — which licences may enter a project, how much a feature
    may pull, and how hard a session may search. The budget itself is not here: triangles and
    texture megapixels come from the art bible's `assets` block, so one number is authoritative
    (`core/assets.py` measures the bytes against it either way).
    """

    enabled: bool = True
    base_url: str = "https://patch.gg/api/v1"
    #: Name of the environment variable holding an optional API key. Search and the file URLs are
    #: public; a sign-in-gated download stays a named refusal until this is exported.
    token_env: str = "GB_ASSET_LIBRARY_TOKEN"
    timeout_s: float = 20.0
    attempts: int = 3
    licenses: list[str] = field(default_factory=lambda: list(_safe_licenses()))
    vendor_dir: str = "assets"
    max_mb_per_asset: float = 40.0
    max_mb_per_feature: float = 250.0
    max_items: int = 20
    max_searches_per_session: int = 60
    require_ready: bool = True
    #: A model with flat-coloured materials is placeholder art; the AAA bar breaches on it anyway,
    #: so refusing it at the door saves the feature the download and the disappointment.
    require_pbr_for_library_models: bool = True
    #: Shared with `make install` (the same `GB_ASSET_LIBRARY_CACHE`): the installer warms the licence
    #: texts here, the lane reads them offline. Two directories would mean an offline run with nothing
    #: to quote.
    cache_dir: str = field(default_factory=lambda: os.environ.get(
        "GB_ASSET_LIBRARY_CACHE", "~/.cache/gamebuilder/library"))


@dataclass
class QualityConfig:
    """The bar a feature must clear before the factory commits it (see core/quality.py).

    `bar` is what is *measured and reported*: slice = honesty gates only, aaa = also fps/frame-time/
    draw-call/frame gates. `blocking` is what can *stop a commit*; leaving it on `slice` means the
    AAA gates are scored and printed but do not deadlock feature 1, which is the honest way to hold
    a quality target you intend to climb toward.
    """

    bar: str = "slice"                     # slice | aaa
    blocking: str = "slice"                # which gates may refuse a commit: slice | aaa


@dataclass
class AutopilotConfig:
    """The unattended outer loop: one feature per disposable agent session, forever.

    Every number here exists because an infinite loop needs *stopping* conditions more carefully
    than starting ones. A run is bounded by features, wall-clock, per-feature turns, consecutive
    failures and a stop file; the default is unbounded features but never unbounded failures.
    """

    #: 0 (the default) = no turn cap: a session iterates until the model stops calling tools
    #: or the wall clock below stops it. A turn is a request, not a unit of work.
    max_turns_per_feature: int = 0
    minutes_per_feature: float = 35.0       # wall-clock ceiling per feature (engine passes are slow here)
    max_feature_attempts: int = 3           # then the feature is retired as `failed`
    #: How many repeats of one failure fingerprint count as a *streak* — the trigger the escape ladder
    #: reads. It used to double as the give-up rule, and that is how an 88-minute run on this box ended
    #: with zero features shipped and no traceback: nothing was wrong with the box, a policy counter
    #: told the loop to go home while a named, fixable blocker sat unfixed. It is a trigger only now.
    halt_after_failures: int = 3
    # ---- the loop does not stop itself (see gamebuilder/core/stuck.py). Aborting, the AUTOSTOP file,
    # a feature budget or a wall-clock budget are human intent and still end a run. Failure is answered
    # by a move — repair the blocker, decompose, rotate, breakout, wait — and never by `break`.
    #: 0 (the default) = the loop never quits on failures. A human may re-arm the old behaviour by
    #: name (`GB_AUTOPILOT_STOP_AFTER_FAILURES=5`, or --stop-after-failures): then it stops, and says it was asked.
    stop_after_failures: int = 0
    #: consecutive unverified features before the ladder starts climbing (1 = change tack immediately)
    escalate_after_failures: int = 1
    # ---- the livelock lane (core/livelock.py). The circuit breaker is per session and dies with the
    # transcript, so a run could repeat one refusal for a day and never notice: 26 hours, 26 features,
    # ~40M tokens and zero commits on this box, every one refused by the reviewer for the same reason,
    # each answer bought with four-to-seven fresh sessions. These counters are cross-session, and they
    # only ever *reduce spending* and *notify a person* — no number here can make a feature pass.
    #: Same refusal, same bytes, this many times ⇒ the answer will not change: stop buying the opinion
    #: and hand the block to a person. 0 disables the guard, which only means paying for reprints again.
    stall_after_verdicts: int = 3
    #: Consecutive attempts on one feature with byte-identical inputs, nothing shipped and nothing
    #: written, before QA/reviewer stop being convened on it (a build system's up-to-date check).
    stall_after_attempts: int = 2
    #: Off ⇒ the reviewer is convened however often it repeats itself. This is a spending governor, not
    #: a gate: switching it off cannot un-block a commit, only re-bill the same verdict.
    review_reprint_guard: bool = True
    stuck_rest_s: float = 240.0             # one bounded wait when the box or the queue says "not yet"
    stuck_rest_cap_s: float = 900.0         # ...and the ceiling on its exponential growth
    stuck_repair_caps: int = 2              # repair attempts per blocker before escalating
    stuck_decompose_caps: int = 2            # splits per feature before escalating
    stuck_breakout_caps: int = 2             # "different approach" sessions per feature before rotating
    #: which roles may be handed the breakout brief. Authors only: a QA session told to get creative
    #: about architecture starts writing the code it is meant to be judging.
    stuck_breakout_roles: str = "engineer"
    #: The robot factory's idea machine (core/generate.py): when the queue is empty, the offline scan
    #: names the absences nobody has been assigned to and they become features. Off = only the planner
    #: may add work, which is how a run ends up with "nothing left to do" while the scan lists faults.
    auto_backlog: bool = True
    stuck_produce_every_s: float = 30.0     # minimum seconds between two looks at the measurement
    stuck_produce_batch: int = 4            # features queued per produced batch
    stuck_revive_extra: int = 1             # attempts bought when a retired feature gets another pass
    #: How many times one feature may be bought back from retirement. The receipts (why + when) are
    #: stored on the feature, because "run it again" is what burned 88 minutes and zero commits.
    stuck_revive_max: int = 2
    #: Ceiling on the supervisor's backoff between recovered crashes (core/autopilot.py:run). A bug that
    #: fires every cycle must not become a hot loop, and must not become an exit either.
    incident_backoff_cap_s: float = 120.0
    idle_sleep_s: float = 2.0               # breathing room between sessions (watchdog, disk, git)
    # When the queue drains the factory does not exit: ideas come from the planner, then from the
    # measurement, then from work retired at the attempt ceiling, and only then from waiting. These two
    # numbers keep that safe to leave running — how long to sit between replans, and how many replans to
    # *ask the model* for before relying on the offline generator alone (0 = ask every time).
    idle_replan_s: float = 240.0
    max_idle_cycles: int = 0
    # Failure pressure relief: back off and try the next feature instead of halting on the first
    # bad streak; halt only when the *same* failure keeps returning. Repeating one fingerprint is a
    # broken box, not a hard feature, and spinning on it is how a GPU gets burned all night.
    failure_backoff_base_s: float = 5.0
    # ---- live input lane (core/steer.py). `gamebuilder steer` appends to a file from another
    # process; the loop takes it at a seam — between agent turns, or at a role/feature boundary —
    # and receipts every delivery. Every one of these is a *cap*: an operator watching a long run
    # must be able to make it longer, never unbounded, which is the same rule the GPU seat and the
    # memory gate follow because the failure being guarded is a GPU burning all night.
    steer_file: str = ".gamebuilder/steer.jsonl"
    steer_notes_per_turn: int = 2         # guidance injected between two turns, per turn
    steer_note_chars: int = 2000          # one sentence, not a design doc pasted into a queue
    steer_poll_s: float = 0.5             # how hard the idle sleeps poll for new input
    steer_extend_turns_max: int = 15      # extra turns one `extend` may grant
    steer_extensions_max: int = 3         # ...per feature, then the cap stands however they ask
    steer_guidance_max: int = 6           # notes a role's brief may carry (oldest dropped)
    failure_backoff_cap_s: float = 300.0
    stop_file: str = ".gamebuilder/AUTOSTOP"
    min_available_gib: float = 9.0          # refuse to start another feature below this
    max_psi_some_avg10: float = 40.0        # /proc/pressure/memory: a leading indicator MemAvailable is not
    push: bool = False                      # publish each verified feature commit (see safety.allow_push)
    push_remote: str = "origin"
    plan_from_transcript: bool = True       # let each session extend the backlog before it dies
    # ---- the team is scheduled from data, not from a fixed pipeline (see core/factory.py).
    # Every one of these is a *cost* governor: each removes sessions, engine passes or tokens from a
    # feature, and none of them can remove a gate. A skipped role is a role that had nothing to
    # measure, and the skip is recorded in the run metrics with a reason — never silently dropped.
    share_context: bool = True             # one offline read per feature, handed to every role
    skip_designer_when_spec_ready: bool = True   # spec already agreed + criteria + verify named
    skip_reviewer_when_qa_failed: bool = True    # a reviewer can only block; QA already did
    precheck_before_qa: bool = True        # engine-free structural gate before QA buys GPU time
    # ---- the invariant lane (core/invariants.py + godot_cli_spec). Logic is checked by playing the
    # game on seeded random input and trying to falsify what the design claimed; these bound the cost,
    # because a trial is frames pumped inside one engine boot, not another boot.
    spec_lane: bool = True                 # falsified rules veto the commit and staff their own fix
    spec_trials: int = 4                   # seeded schedules per call (one boot, not N boots)
    spec_frames: int = 180                 # process frames pumped per trial
    #: How many times the *same* set of open counterexamples may buy a repair pass before the loop
    #: stops paying and tells a person. 0 disables the guard (every pass is bought), -1 is unbounded.
    spec_repair_max: int = 2
    # How often a run may boot the rules probe on the *supervisor's* account when no role called
    # `godot_cli_spec` itself. A gate that depends on the model remembering to run it is a gate the
    # model can forget, and an unpoliced game must not read as green by omission.
    spec_probe_per_run: int = 4
    # ---- the counterfactual lane (core/counterfactual.py + godot_cli_perturb). The paper's fourth
    # instrument (§3.1) and the cure for the loop that only observes (§3.2: without "controlled
    # perturbation, measurement and recalibration" it "operates within a self-referential data loop,
    # potentially leading to epistemic drift"). Each experiment is two arms of one seeded play — same
    # schedule, same frozen RNG — differing only in the variable the loop moved on purpose.
    causal_lane: bool = True             # falsified explanations veto the commit and staff their fix
    causal_frames: int = 180             # process frames pumped per arm
    #: Boots the supervisor may spend testing explanations no role tested (0 = never boot; the lane
    #: still reports the claims as untested, which the AAA bar reads as a breach, not a pass).
    causal_probe_per_run: int = 2
    #: How many times the same open refutation set may buy a repair pass. 0 disables the guard, -1 is
    #: unbounded; either way the repeat is still said out loud, like the counterexample ledger's.
    causal_repair_max: int = 2
    # ---- the abductive lane (core/abduction.py + core/model.py). The paper's third instrument (§3.1:
    # "the deeper epistemic leap occurs with abduction — the generation of new, causally plausible
    # explanations") and the outer loop's model updating (§3.5). The loop had observation, falsification
    # and intervention but no generator: every question it ever asked came from a design brief written
    # once. Proposals are free to make (an offline scan plus captures already on disk); only boots are
    # rationed, and nothing here can make a feature pass.
    abduction_lane: bool = True             # propose, rank, queue, brief; never decide
    #: The dovetail bound (§3.1: bounded search "to avoid infinite regress while maintaining epistemic
    #: openness"). An unbounded enumeration is a queue nobody drains and a brief nobody reads.
    abduction_candidates: int = 12
    #: A hypothesis that has to name more than this is not worth the boot it would ask for.
    abduction_max_complexity: int = 40
    #: Boots the supervisor may spend on a queued candidate no role tested (0 = never boot). One boot is
    #: one two-arm experiment; the same candidate is never asked twice in a run.
    abduction_probe_per_run: int = 1
    #: Regenerate `docs/MODEL.md` + `.gamebuilder/model.json` at each feature boundary. A render of files
    #: already on disk: no engine, no GPU seat, no completion.
    model_card: bool = True
    # ---- the architecture lane (core/architecture.py + tools/arch.py). A full module contract —
    # every script, its api/signals, the one module that writes each state value, the boundaries, and
    # the happy *and* unhappy case with the oracle that proves each — designed once per session before
    # any role is convened, reviewed by **four gates**, and re-drafted until it passes. The motto is
    # "re-draft until the architecture is ready", and "without stopping" is literal: an unready
    # document costs another draft and a note to a person, never an exit (rule 18).
    architecture_lane: bool = True          # design, review, drift, report; never vetoes a commit
    #: Drafts the design phase will ask the model for in one call before it keeps the best it has.
    #: Bounded because an unbounded inner loop on one GB10 is a hang by another name; the *outer*
    #: loop is unbounded — every feature boundary asks again until the four gates pass. 0 = never ask,
    #: and the enforceable fallback is still reviewed rather than waved through.
    arch_review_rounds: int = 3
    #: Completions a feature may buy re-drafting an unready document (0 = the lane only reads).
    arch_redraft_per_feature: int = 1
    #: Amendments one feature may propose before the lane stops paying for the same opinion. A bound on
    #: **spending**, never on working: the record goes to the ledger as unresolved work, the feature
    #: builds to the contract on disk, and the design lane re-drafts at the next boundary. Nothing here
    #: waits for a person and nothing here writes a "somebody must decide" file.
    arch_amend_per_feature: int = 3
    #: The research paper (`core/paper.py`): `docs/RESEARCH.md` + `.gamebuilder/paper.json`,
    #: regenerated at every feature boundary from artefacts already on disk. Free (offline reads —
    #: no engine, no seat, no completion), reports verdicts and holds none; switching it off hides
    #: the document, not the facts the ledgers already record.
    paper_lane: bool = True
    # ---- the experiment allocator (§3.3): which measurement to pay for next, by gain per cost tier.
    # These are *spending* knobs only: no gate, bar, ledger or role scope reads the agenda to decide
    # anything, and every one of them refuses with a sentence naming the number that ran out.
    agenda_lane: bool = True                 # one place compares the spends; never adjudicates
    agenda_spends_per_feature: int = 2       # ceiling on supervisor-bought boots for one feature
    agenda_reask_per_feature: int = 1        # re-asks of a believed-but-unrepeated causal claim
    agenda_rerun_per_feature: int = 1        # reruns that could settle an open falsified rule
    agenda_probe_per_feature: int = 1        # probes of a queued abductive question
    #: §3.5's larger loop: a *refuted* hypothesis gets re-asked **once** per set of bytes, and only when
    #: the fact it was about is still unexplained and the game has since been made of different bytes.
    #: 0 switches the lane off; it is a boot budget, never a verdict (§3.5 revives work, not beliefs).
    agenda_revisit_per_feature: int = 1
    #: How long a self-contradicting perturb gauge stays untrusted for *spending*. Bounded like every
    #: other gate on this box: the fault stays readable forever, the refusal expires.
    causal_gauge_quarantine_s: float = 1800.0
    repair_passes_per_feature: int = 1     # named-error repair passes bought before QA re-runs
    #: A named repair pass has one file to change. Giving it the feature's whole wall clock is
    #: what let a live run spend seven minutes on 13 reads and 0 writes; these bound the pass.
    repair_minutes: float = 3.0
    repair_turns: int = 0                   # 0 = whatever the role's own turn policy allows
    record_costs: bool = True              # .gamebuilder/run_metrics.jsonl (per role, per feature)
    lessons_in_brief: int = 5              # past failures retrieved into a role's brief (0 = none)
    # ---- the loop's own camera (core/shots.py). The pictures go to the panel and to nothing else:
    # a photograph is for the human, and no gate reads it. Each bound is real because a screenshot is
    # a full engine boot under a GL context — the most expensive thing this box does besides the
    # model — so the camera is occasional by construction rather than by taste.
    take_screenshots: bool = True
    screenshots_per_feature: int = 1       # one picture of the thing QA just measured
    screenshot_min_gap_s: float = 240.0    # ...and never two pictures of the same moment
    screenshots_per_run: int = 8           # the whole-run ceiling (0 = none, which is not the default)
    screenshot_width: int = 960
    screenshot_height: int = 540
    screenshot_frames: int = 30            # frames to pump before grabbing one (lets the scene load)


@dataclass
class SafetyConfig:
    """Static guard rails; see gamebuilder.safety."""

    allow_shell: bool = True
    # Read-before-edit (see `Agent._blind_edit`). An agent that edits a file it has not read this
    # session is writing from memory: the `old_text` is a guess, the guess costs an engine pass to
    # discover, and on this box an engine pass costs the one GPU seat. Reads are not scarce here —
    # the model is local and there is no per-token bill — so forcing one is close to free. It stays a
    # knob because it is friction rather than safety: the refusal is a decision the model undoes by
    # calling `fs_read`, unlike the jail, the watchdog admission and the evidence gate, which refuse
    # whatever this says. Off with safety.read_before_edit=false or GB_READ_BEFORE_EDIT=0.
    read_before_edit: bool = True
    # ADR-before-code (see `core/adr.py`, `Agent._adr_gate`). The engineer's second required artefact:
    # a mutating call to a code path is refused until an *accepted* decision covers that path, so the
    # design gets argued where it is still arguable and the code is where it stops being arguable.
    # Like read-before-edit this is friction, not safety — the model undoes the refusal by writing the
    # record, which is the whole point — so it is a knob, and unlike the jail/watchdog/evidence gate it
    # is not a refusal nobody can lift. Off with safety.adr_required=false or GB_ADR_REQUIRED=0; the
    # bar keeps scoring the register either way, because "we have no decisions recorded" is a fact a
    # person should still see, not a thing the switch hides.
    adr_required: bool = True
    # Contract-before-code (see `Agent._arch_gate`, `core/architecture.py`). The third door in the same
    # family — the module contract exists, then the decision is recorded, then the code is written — and
    # the third knob for the same reason: it is friction the model undoes by doing the work, not safety.
    # The supervisor guarantees a document exists before an authoring session (`GameFactory
    # ._prepare_contract`: stored file → the injected drafter → the enforceable fallback), so a refusal
    # here means the loop's own drafting failed and the reason is in the run log. Off with
    # safety.arch_required=false or GB_ARCH_REQUIRED=0; the bar keeps scoring the contract either way.
    arch_required: bool = True
    # git subcommands that must never run, however the model phrases them.
    git_blocked_subcommands: list[str] = field(
        default_factory=lambda: ["push", "filter-branch", "gc --prune=now"]
    )
    block_force_push: bool = True
    block_hard_reset: bool = True
    block_clean: bool = True
    # Extra regex deny-list merged over the built-in one (checked against shell strings).
    extra_deny: list[str] = field(default_factory=list)
    require_approval_for_heavy: bool = True
    # An interactive session is **full-permission** by default: a headless engine pass (godot
    # validate/import/test/screenshot, sculta generate) is what this box exists
    # for, and stopping a human 40 times a session to type `y` trains them to approve without
    # reading. What is *not* config: the deny-list, the workspace jail, watchdog admission,
    # the evidence gate and RISK-tier actions — those still refuse or still ask, see
    # `Guard.needs_approval`, and there is deliberately no knob for RISK. Set
    # safety.auto_approve=false (or GB_AUTO_APPROVE=0, or `/auto off`) to bring the modals back.
    auto_approve: bool = True
    # Publishing is opt-in (M-GITPOLICY). Off by default: `push` is a human decision, so the agent has
    # no push tool at all and the guard refuses `git push` outright. When it is on, exactly one audited
    # door opens — the harness pushing a *verified* commit — and force/tag/mirror push stays refused.
    # The shell lane keeps the `git push` deny rule either way, so enabling this never gives the model
    # a side door to egress.
    allow_push: bool = False
    # Files that must not be written even inside the jail.
    deny_write_globs: list[str] = field(default_factory=lambda: [
        ".git/**", "**/*.dll", "**/*.so", "**/*.exe", "**/.env", "**/.env.*",
        "**/id_rsa", "**/*.pem", "**/*.key",
    ])


log = logging.getLogger("gamebuilder.config")


@dataclass
class PathsConfig:
    workspace: Path = field(default_factory=lambda: Path.cwd())
    state_dir: Path = field(default_factory=lambda: _default_state_dir())

    @property
    def docs_dir(self) -> Path:
        return self.workspace / "docs"

    @property
    def sessions_dir(self) -> Path:
        return self.state_dir / "sessions"

    @property
    def logs_dir(self) -> Path:
        return self.state_dir / "logs"

    @property
    def artifacts_dir(self) -> Path:
        return self.workspace / ".gamebuilder"


@dataclass
class AppConfig:
    llm: LLMConfig = field(default_factory=LLMConfig)
    ctx: ContextConfig = field(default_factory=ContextConfig)
    host: HostSafetyConfig = field(default_factory=HostSafetyConfig)
    godot: GodotConfig = field(default_factory=GodotConfig)
    sculta: ScultaConfig = field(default_factory=ScultaConfig)
    autopilot: AutopilotConfig = field(default_factory=AutopilotConfig)
    library: AssetLibraryConfig = field(default_factory=AssetLibraryConfig)
    quality: QualityConfig = field(default_factory=QualityConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    verbose: bool = False
    # Print every streamed token to stderr (used by tests and `--trace`).
    trace_llm: bool = False

    # -- helpers ----------------------------------------------------------- #
    def ensure_dirs(self) -> None:
        for p in (self.paths.docs_dir, self.paths.sessions_dir,
                  self.paths.logs_dir, self.paths.artifacts_dir):
            p.mkdir(parents=True, exist_ok=True)

    def redacted(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        if d.get("llm", {}).get("api_key"):
            d["llm"]["api_key"] = "***"
        return d


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #
_SECTIONS = {
    "llm": LLMConfig, "ctx": ContextConfig, "host": HostSafetyConfig,
    "godot": GodotConfig, "sculta": ScultaConfig,
    "autopilot": AutopilotConfig,
    "library": AssetLibraryConfig,
    "quality": QualityConfig,
    "safety": SafetyConfig, "paths": PathsConfig,
}

_BOOLS = {"allow_shell", "read_before_edit", "adr_required", "arch_required", "block_force_push", "block_hard_reset", "block_clean",
          "require_approval_for_heavy", "require_approval_for_risk", "auto_approve",
          "allow_push", "enable_thinking", "verbose", "trace_llm",
          "push", "plan_from_transcript",
          "enabled", "require_ready", "require_pbr_for_library_models"}
_INTS = {"context_tokens", "max_completion_tokens", "max_concurrency", "max_retries",
         "keep_recent_tokens", "reserve_tokens", "summary_max_tokens",
         "max_tool_result_chars", "max_file_read_chars", "top_k", "seed",
         "samples", "test_timeout_s",
         "max_turns_per_feature", "max_feature_attempts", "halt_after_failures",
         "stop_after_failures", "escalate_after_failures", "stuck_repair_caps",
         "stuck_decompose_caps", "stuck_breakout_caps", "stuck_revive_extra", "stuck_revive_max",
         "stuck_produce_batch",
         "max_idle_cycles",
         "attempts", "max_items", "max_searches_per_session"}
_FLOATS = {"trigger_ratio", "chars_per_token", "reserve_gib", "warn_gib",
           "critical_gib", "emergency_gib", "poll_interval_s", "sculta_as_cap_gib",
           "shell_as_cap_gib",
           "hard_timeout_s", "gpu_poll_interval_s", "request_timeout_s",
           "first_token_timeout_s", "idle_event_timeout_s",
           "retry_base_delay_s", "retry_max_delay_s",
           "timeout_s", "temperature", "top_p",
           "presence_penalty", "frequency_penalty", "validate_timeout_s",
           "import_timeout_s", "test_timeout_s", "smoke_timeout_s", "export_timeout_s",
           "min_fps", "minutes_per_feature", "idle_sleep_s", "idle_replan_s",
           "failure_backoff_base_s", "failure_backoff_cap_s", "min_available_gib",
           "max_psi_some_avg10", "max_mb_per_asset", "max_mb_per_feature",
           "stuck_rest_s", "stuck_rest_cap_s", "stuck_produce_every_s",
           "incident_backoff_cap_s"}


def _default_state_dir() -> Path:
    override = _env("STATE_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "gamebuilder"


def _safe_licenses() -> tuple[str, ...]:
    """The allowlist's one spelling lives in `core.library`; a copy here is one refactor away from
    shipping a game under a licence somebody removed on purpose.
    """
    try:
        from .core.library import SAFE_LICENSES
        return tuple(SAFE_LICENSES)
    except Exception:                                       # noqa: BLE001 - a config load never raises
        return ("CC0-1.0", "CC-BY-4.0", "MIT")


def _env(name: str) -> str | None:
    for prefix in ("GAMERBUILDER_", "GB_"):
        v = os.environ.get(prefix + name)
        if v not in (None, ""):
            return v
    return None


def _coerce(section: str, key: str, raw: str, current: Any) -> Any:
    """Apply an operator's string to a typed field. The type already in the config is the authority.

    Two bugs lived here, both silent, both found by sweeping **every** field rather than the listed ones:

    * a field missing from the name lists arrived as the raw **string**, so `GB_AUTOPILOT_RECORD_COSTS=0`
      set the cost-ledger governor to truthy "0" — the variable that names a governor could not switch it
      off, and a wrong knob is worse than no knob because it gets believed;
    * a name in the wrong list truncated the value: `godot.test_timeout_s` is a float while its name sits
      in `_INTS`, so `GB_GODOT_TEST_TIMEOUT_S=3.5` quietly became 3 seconds of patience.

    The lists still decide fields whose default carries no type to infer from. A value that cannot be
    parsed keeps the default and is named in the log: a config load never raises, because a mistyped
    variable must not take down a run nobody is watching — and silence is the failure this removes.
    """
    if isinstance(current, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(current, int) and not isinstance(current, bool):
        return _number(section, key, raw, lambda s: int(float(s)), current)
    if isinstance(current, float):
        return _number(section, key, raw, float, current)
    if key.endswith("_dir") or key in ("workspace",):
        return Path(raw).expanduser()
    if isinstance(current, (list, tuple)):
        parts = [s.strip() for s in str(raw).replace(";", ",").split(",") if s.strip()]
        return tuple(parts) if isinstance(current, tuple) else parts
    if key in _BOOLS:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if key in _INTS:
        return _number(section, key, raw, lambda s: int(float(s)), current)
    if key in _FLOATS:
        return _number(section, key, raw, float, current)
    return raw


def _number(section: str, key: str, raw: str, cast: Callable[[str], Any], current: Any) -> Any:
    """A number the operator typed, or the value that was already there — with the failure named.

    A config load never raises: a mistyped environment variable is not a reason to take down a run that
    nobody is watching, and silently keeping the default would be the same silence this lane exists to
    remove. So it keeps the default *and* says which variable it is talking about.
    """
    try:
        return cast(str(raw).strip())
    except (TypeError, ValueError):
        log.warning("%s.%s: ignoring %r — not a number, keeping %r", section, key, raw, current)
        return current


def _apply_json(cfg: AppConfig, data: dict[str, Any], origin: str = "") -> None:
    for sec, values in data.items():
        if sec in ("verbose", "trace_llm"):
            setattr(cfg, sec, str(values).lower() in ("1", "true", "yes", "on"))
            continue
        section = getattr(cfg, sec, None)
        if section is None or not isinstance(values, dict):
            continue
        for k, v in values.items():
            if not hasattr(section, k):
                continue
            current = getattr(section, k)
            # **An empty string may not erase a value another file named.** A project's
            # `.gamebuilder/config.json` that never mentioned the engine — but carried
            # `"binary": ""` because something wrote its defaults out — used to silently un-pin the
            # Godot the operator had pinned in `~/.config/gamebuilder/config.json`, and the box then
            # booted whatever a bounded home sweep happened to find: a different engine, chosen by
            # nobody, with no line anywhere saying so (rule 7's "name the override rather than
            # swallowing it", pointed at file-over-file instead of env-over-file). Empty means
            # "nobody answered", not "I withdraw it" — and the field's own default is already empty,
            # so this only ever refuses a *clobber*, never a setting. The same rule protects a `Path`
            # field, where `""` would become `.`. An operator who really wants the probe back names
            # it below; an env var set to empty is already no opinion (`_env`).
            if isinstance(v, str) and not v.strip() and (
                    isinstance(current, str) and current.strip() or isinstance(current, Path)):
                log.warning("config %s: ignoring the empty %s.%s — %s.%s=%r is kept. An empty "
                            "value in a config file is nobody answering, not a withdrawal; to ask "
                            "for the built-in default instead, delete the key from the file that "
                            "set it, or override it in the environment with GB_%s_%s=…",
                            origin or "<file>", sec, k, sec, k, current, sec.upper(), k.upper())
                continue
            if isinstance(current, bool):
                v = (v if isinstance(v, bool)
                     else str(v).lower() in ("1", "true", "yes", "on"))
            elif isinstance(current, Path):
                v = Path(str(v)).expanduser()
            elif isinstance(current, int) and not isinstance(current, bool):
                v = int(v)
            elif isinstance(current, float):
                v = float(v)
            elif isinstance(current, list):
                v = [str(x).strip() for x in (v if isinstance(v, (list, tuple))
                                              else str(v).replace(";", ",").split(","))
                     if str(x).strip()]
            setattr(section, k, v)


def _merge_file(cfg: AppConfig, path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception as exc:                                # noqa: BLE001
        print(f"[gamebuilder] ignoring unreadable config {path}: {exc}", file=sys.stderr)
        return False
    _apply_json(cfg, data, origin=str(path))
    return True



# Every `GB_<NAME>` / `GAMERBUILDER_<NAME>` the product documents, mapped to (section, field). It is a
# module-level table rather than a local so tests/test_config_surface.py can prove each one arrives:
# an alias with a typo is invisible, the override is simply ignored, and only the operator notices.
ALIASES: dict[str, tuple[str, str]] = {
        "BASE_URL": ("llm", "base_url"),
        "MODEL": ("llm", "model"),
        "API_KEY": ("llm", "api_key"),
        "CONTEXT_TOKENS": ("llm", "context_tokens"),
        "MAX_NUM_SEQS": ("llm", "max_concurrency"),
        "ENABLE_THINKING": ("llm", "enable_thinking"),
        "HOST_RESERVE_GIB": ("host", "reserve_gib"),
        "WARN_GIB": ("host", "warn_gib"),
        "CRITICAL_GIB": ("host", "critical_gib"),
        "EMERGENCY_GIB": ("host", "emergency_gib"),
        "PROJECT": ("paths", "workspace"),
        "WORKSPACE": ("paths", "workspace"),
        "GODOT_BIN": ("godot", "binary"),
        "GODOT_PATH": ("godot", "binary"),
        "GODOT_PROJECT": ("godot", "project_path"),
        "GODOT_RENDERER": ("godot", "renderer"),
        "GODOT_MIN_FPS": ("godot", "min_fps"),
        "SCULTA": ("sculta", "binary"),
        "FORMA": ("sculta", "binary"),
        "COMPACTION_RATIO": ("ctx", "trigger_ratio"),
        "ALLOW_SHELL": ("safety", "allow_shell"),
        "READ_BEFORE_EDIT": ("safety", "read_before_edit"),
        "AUTO_APPROVE": ("safety", "auto_approve"),
        "ALLOW_PUSH": ("safety", "allow_push"),
        "AUTOPILOT_PUSH": ("autopilot", "push"),
        "AUTOPILOT_TURNS": ("autopilot", "max_turns_per_feature"),
        "AUTOPILOT_MINUTES": ("autopilot", "minutes_per_feature"),
        "AUTOPILOT_IDLE_S": ("autopilot", "idle_replan_s"),
        "ASSET_LIBRARY": ("library", "enabled"),
        "ASSET_LIBRARY_URL": ("library", "base_url"),
        "ASSET_LIBRARY_LICENSES": ("library", "licenses"),
        "ASSET_LIBRARY_DIR": ("library", "vendor_dir"),
        "ASSET_LIBRARY_MAX_MB": ("library", "max_mb_per_asset"),
        "ASSET_LIBRARY_CACHE": ("library", "cache_dir"),
        # The two knobs that decide how long a session waits on someone else's endpoint. A CI box with
        # no route to the library wants one fast attempt, not three with backoff — and a test that
        # points the lane at a refused port must not spend a minute discovering that.
        "LIBRARY_TIMEOUT_S": ("library", "timeout_s"),
        "LIBRARY_ATTEMPTS": ("library", "attempts"),
        "LIBRARY_MAX_MB_FEATURE": ("library", "max_mb_per_feature"),
        "QUALITY_BAR": ("quality", "bar"),
        "QUALITY_BLOCKING": ("quality", "blocking"),
        "AUTOPILOT_FOREVER": ("autopilot", "max_idle_cycles"),
        # The give-up rule the loop no longer applies to itself: a person has to name it. Bounded
        # waits for a hurting box are the default; these are for someone who wants an exit.
        "AUTOPILOT_STOP_AFTER_FAILURES": ("autopilot", "stop_after_failures"),
        "AUTOPILOT_ESCALATE_AFTER": ("autopilot", "escalate_after_failures"),
}


def _apply_env(cfg: AppConfig) -> None:
    # Serving-stack / operator variables, verbatim from the deployment profile (table at ALIASES).
    for name, (sec, key) in ALIASES.items():
        raw = _env(name)
        if raw is None:
            continue
        section = getattr(cfg, sec)
        current = getattr(section, key)
        if isinstance(current, bool):
            val = raw.strip().lower() in ("1", "true", "yes", "on")
        elif isinstance(current, Path):
            val = Path(raw).expanduser()
        elif isinstance(current, int) and not isinstance(current, bool):
            val = int(float(raw))
        elif isinstance(current, float):
            val = float(raw)
        elif isinstance(current, list):
            # An env var is a comma list; without this `GB_ASSET_LIBRARY_LICENSES=CC0-1.0,MIT`
            # landed as one string, and iterating a string yields characters — so the licence
            # allowlist silently became {C,C,0,-,1,...} and every asset was refused.
            val = [s.strip() for s in str(raw).replace(";", ",").split(",") if s.strip()]
        else:
            val = raw
        setattr(section, key, val)

    # Generic escape hatch: GAMERBUILDER_<SECTION>_<KEY>
    for prefix in ("GAMERBUILDER_", "GB_"):
        for env_key, raw in os.environ.items():
            if not env_key.startswith(prefix):
                continue
            body = env_key[len(prefix):].lower()
            for sec in _SECTIONS:
                if body.startswith(sec + "_"):
                    key = body[len(sec) + 1:]
                    if hasattr(getattr(cfg, sec), key):
                        section = getattr(cfg, sec)
                        setattr(section, key, _coerce(sec, key, raw, getattr(section, key)))


def load_config(workspace: Path | str | None = None,
                config_file: Path | str | None = None) -> AppConfig:
    """Resolve the one answer everything else is built on: which project are we working on.

    An explicit `workspace=` argument outranks `GB_WORKSPACE`/`GB_PROJECT`, and the answer is fixed
    *before* the config files are merged — the project-local `.gamebuilder/config.json` is found
    under the workspace, so deciding it late meant an operator with the env var exported got the
    jail rooted at one tree while the journal (docs, evidence, checkpoints) wrote into another:
    reads and writes on two different projects, with the display path pointing at neither.
    """
    explicit = Path(workspace).expanduser().resolve() if workspace else None
    if explicit is None:
        seeded = Path(_env("PROJECT") or _env("WORKSPACE") or Path.cwd())
        explicit = seeded.expanduser().resolve()

    cfg = AppConfig()
    cfg.paths.workspace = explicit

    cfg_file = Path(config_file).expanduser() if config_file else None
    _merge_file(cfg, Path.home() / ".config" / "gamebuilder" / "config.json")
    _merge_file(cfg, cfg.paths.workspace / ".gamebuilder" / "config.json")
    if cfg_file:
        _merge_file(cfg, cfg_file)

    _apply_env(cfg)

    if cfg.paths.workspace != explicit:
        # named, not swallowed: the operator who exports GB_WORKSPACE and also passes --dir is
        # entitled to know which one the box is about to edit
        log.warning("workspace %s (from the environment) ignored — the explicit argument %s wins",
                    cfg.paths.workspace, explicit)
        cfg.paths.workspace = explicit

    cfg.llm.base_url = cfg.llm.base_url.rstrip("/")
    if not cfg.llm.api_key:
        cfg.llm.api_key = os.environ.get(cfg.llm.api_key_env, "")
    if cfg.llm.max_concurrency < 1:
        cfg.llm.max_concurrency = 1
    cfg.paths.workspace = cfg.paths.workspace.expanduser().resolve()
    return cfg
