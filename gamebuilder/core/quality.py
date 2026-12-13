"""The quality bar: 'AAA' translated into things a machine can refuse to accept.

"Make it AAA" is not a requirement, it is a mood. What can be enforced is the *technique* AAA is
built from, gate by gate, each satisfied only by an artefact that was actually captured:

    green verify · a test tally above zero · a captured frame for visual work · perf numbers inside
    the stated budget · no unfinished-code markers in the diff · provenance on every asset

Two levels, deliberately:

* **slice** (blocking by default) — the honesty gates. Fail these and the feature did not happen:
  no green verify, no commit. This is the evidence gate the repo has always had, plus the marker
  scan and the frame requirement for visual features.
* **aaa** (assessment by default, blocking with `--bar aaa`) — the craft gates: fps, p95-ish frame
  time, draw calls, texture/mesh hygiene. The factory always *scores* against it and prints the
  scorecard, because an unmeasured quality bar is a slogan. Making them blocking before the project
  has a profile pass would just deadlock the loop at feature 1, so the operator opts in.

Either way: absence of evidence is a breach, not a pass. A missing fps number is not "fine".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
#: Markers that mean "this code is not finished". A feature that ships them is a claim without a
#: delivery, which is the failure mode this whole harness exists to catch.
UNFINISHED_MARKERS = ("TODO: implement", "FIXME: broken", "not implemented", "raise NotImplemented",
                      "placeholder for now", "stub: later", "XXX implement")

VISUAL_WORDS = ("visual", "art", "look", "shader", "material", "texture", "ui", "hud", "vfx",
                "particle", "lighting", "sprite", "model", "mesh", "screen")


@dataclass
class Evidence:
    """What was actually measured this feature — not what the model believes."""

    verify_tool: str = ""
    verdict: str = ""
    tests_passed: int = 0
    tests_failed: int = 0
    fps: float | None = None
    frame_ms: float | None = None
    draw_calls: float | None = None
    frame_path: str = ""
    frame_bytes: int = 0
    # Was *this* frame looked at? `frame_reviewed` means a critique exists for the exact bytes on
    # disk (sha + mtime match), so a review of yesterday's screenshot cannot satisfy the gate.
    frame_reviewed: bool = False
    frame_blank: bool = False
    frame_severity: str = ""          # "" | ok | minor | blocking
    # The reviewer's own words about *this* frame (core/vision.py's critique). Carried so the
    # acceptance brief can hand the fixer the diagnosis instead of another investigation; the bar
    # scores on the three fields above and reads none of these.
    frame_observed: str = ""
    frame_missing: list[str] = field(default_factory=list)
    frame_fix: str = ""
    # The planned "done", answered as data (core/acceptance.py). `acceptance_expected == 0` means no
    # criteria were agreed for this feature — which is not the same claim as criteria that passed.
    # ---- AAA: the look target and the asset budget. Both are measurements; absence is a breach.
    # `target_stamp` is the look target this frame verdict was given *against*, `target_expected` the
    # one the project asks for now; a verdict against the old target is as stale as a screenshot of
    # yesterday's build, and just as easy to mistake for evidence.
    target_stamp: str = ""
    target_expected: str = ""
    palette_ok: bool | None = None
    lighting_ok: bool | None = None
    readability_ok: bool | None = None
    polish: int | None = None
    # Lighting is measured in the engine, not in the frame: `env_report_ran` means a
    # `godot_cli_environment` read-back happened for this feature, `env_ok` that the saved scene
    # holds what the target asked for. A frame can look lit and the scene still have no
    # WorldEnvironment — and vice versa — so this is checked beside the visual verdict, not inside it.
    # The instrumented playtest (`godot_cli_playtest`): the feel contract, judged from sampled
    # frames. `playtest_unevidenced` is a breach at the AAA bar even though nothing measured said
    # "no" — a claim nobody checked is not a claim that held.
    playtest_ran: bool = False
    playtest_path: str = ""
    playtest_ok: bool = False
    playtest_failed: list[str] = field(default_factory=list)
    playtest_unevidenced: list[str] = field(default_factory=list)
    playtest_summary: str = ""
    # ---- the invariant lane (`godot_cli_spec`): the rules the design claimed about the game's
    # *logic*, falsified by playing it on seeded random input. A falsified rule breaches at every bar
    # (we measured the thing broken); a game whose logic was never measured breaches only at `aaa`,
    # where an absent measurement has always been a breach rather than a pass.
    spec_ran: bool = False
    spec_path: str = ""
    spec_rules: int = 0
    #: rules that passed, and how many of those the harness read off the node itself (rule 25). A rule
    #: that passed because the game never said otherwise is a statement; a rule the sampler contradicted
    #: nothing about is a measurement — and at `aaa` only the second one counts as evidence.
    spec_passed: int = 0
    spec_passed_engine: int = 0
    #: passed rules that positively say `via: game` — i.e. were decided on the transcript. A capture
    #: that predates the sampler says nothing, and "nothing" is unknown, not an accusation.
    spec_passed_game: int = 0
    spec_failed: list[str] = field(default_factory=list)
    spec_unevidenced: list[str] = field(default_factory=list)
    spec_summary: str = ""
    #: Which pre-registered experiment produced this capture, and which was on file. A verdict that
    #: cannot be tied to the experiment the loop agreed to is unattributed — the bar treats it as
    #: *nothing was measured*, never as green (core/protocol.py; the failure mode the closed-loop
    #: paper calls a self-referential data loop).
    spec_protocol: str = ""
    spec_protocol_registered: str = ""
    spec_agreed: bool = False
    spec_seed: int = 0
    # ---- the counterfactual lane (`godot_cli_perturb`, `core/counterfactual.py`): what the design
    # claimed *causes* what, tested by running the same seeded play twice and changing one thing
    # between the arms. A refuted claim breaches at every bar (we measured the explanation broken);
    # an untested one breaches only at `aaa`, where an absent measurement has always been a breach.
    # `inconclusive` is kept separate from both: it says the gauge could not move, and the loop must
    # not read a broken instrument as either a broken game or a verified one.
    causal_ran: bool = False
    causal_path: str = ""
    causal_claims: int = 0
    #: how many claims the *design* states, from the plan — so the absence gate can tell "nothing was
    #: measured" (a breach at `aaa`) from "nobody claimed anything" (a gap in the design, said by the
    #: plan and the objective rather than refused here).
    causal_claims_expected: int = 0
    causal_refuted: list[str] = field(default_factory=list)
    causal_unmeasured: list[str] = field(default_factory=list)
    causal_inconclusive: list[str] = field(default_factory=list)
    #: Claims whose refutation was withheld because the run stopped measuring while the observable was
    #: still moving (rule 32). They are *untested* work, listed apart so the sentence can name the fix —
    #: more frames — instead of blaming the game or the design.
    causal_censored: list[str] = field(default_factory=list)
    causal_summary: str = ""
    #: held claims whose observable the harness read off the live node tree (`observable_via: engine*`).
    #: A cause measured by the accused is weaker than a cause measured by the instrument, and at the
    #: `aaa` bar the difference is a gate rather than a shade of opinion. Absent = unknown, which is
    #: the same rule every other counter here obeys: an unmeasured 0 never satisfies a bar.
    causal_held: int = 0
    causal_held_engine: int = 0
    #: claims the judge refused to settle because the game's report and the node's own value disagree.
    #: Not a refutation (the game is not on trial for a gauge problem) and not a pass — a fact two
    #: instruments contradict each other about, which the bar refuses rather than averages.
    causal_conflicted: list[str] = field(default_factory=list)
    #: claims the box would not answer twice. `causal_held` already excludes them (an unrepeated answer
    #: is not a measured cause); these two lists exist so the *reason* reaches the feed, and the second
    #: one names who to blame — the gauge, not the game.
    causal_flaky: list[str] = field(default_factory=list)
    causal_instrument_faults: list[str] = field(default_factory=list)
    #: held claims whose observable the harness read off the live node tree (`observable_via: engine*`).
    #: A cause measured by the accused is weaker than a cause measured by the instrument, and at the
    #: `aaa` bar the difference is a gate rather than a shade of opinion.
    causal_held_engine: int = 0
    causal_protocol: str = ""
    causal_protocol_registered: str = ""
    causal_agreed: bool = False
    causal_seed: int = 0
    # ---- the architecture lane (`core/architecture.py`, `tools/arch.py`). The module contract the
    # code was supposed to be written against, and whether it still describes the code. Both gates are
    # charged to **untested work, never to the veto**: a document the loop itself failed to write, or
    # failed to review, is the loop's failure, and honesty machinery that blocks shipping over a gap in
    # its own paperwork is just a new way to stop completing features (rule 30's argument, applied).
    #: Did the lane read a document at all? `False` is an absence, and absence is never a pass.
    arch_ran: bool = False
    #: All four review gates (`coverage`, `enforceability`, `feasibility`, `failure-paths`) passed on
    #: the document currently on disk. `False` also covers "never reviewed" — that is said, not shaded.
    arch_ready: bool = False
    #: Did this session's design promise an architecture at all? A production plan exists ⇒ it did;
    #: with none the absence is a gap in the design, said by the plan, not a breach here (rule 19).
    arch_expected: bool = False
    #: Where the bytes and the document disagree (`drift()` rows): a module the file does not define,
    #: a state value its owner never writes, a dependency the code never uses, a boundary it crossed.
    arch_drift: list[str] = field(default_factory=list)
    arch_summary: str = ""
    # ---- ADR lane (`core/adr.py`): the decision before the code it decides about -------------
    # Same shape as the architecture fields and the same reason: the factory computes them once from
    # the register plus the diff and hands them over as data. A second reader of `.gamebuilder/adr/`
    # would be a second answer to "is this change decided?", and this repo has been bitten by that
    # three times. `adr_expected` is a fact about the *diff*, not an echo of a config knob: code
    # changed in this feature, so a decision was owed for it.
    adr_ran: bool = False
    adr_expected: bool = False
    adr_missing: list[str] = field(default_factory=list)
    adr_after_the_fact: list[str] = field(default_factory=list)
    adr_unknown: bool = False          # the register could not be read: unknown, never covered
    adr_covered: int = 0
    env_report_ran: bool = False
    env_report_path: str = ""
    env_ok: bool = False
    env_mismatches: list[str] = field(default_factory=list)
    env_summary: str = ""
    asset_audit_ran: bool = False
    asset_audit_ok: bool = True
    asset_breaches: list[str] = field(default_factory=list)
    tris_total: int = 0
    tris_max: int = 0
    texture_mp_total: float = 0.0
    pbr_materials: int = 0
    materials: int = 0
    # ---- Third-party assets taken from the open library (`core/library.py`). The receipt is the
    # artefact: written by the lane that pulled the bytes, re-hashed by the bar. A vendored file that
    # is missing, whose bytes drifted, whose licence is off the allowlist or whose CC-BY credit line
    # never reached docs/CREDITS.md is a breach — none of those are things a test suite can see.
    library_vendored: int = 0
    library_ok: bool = True
    library_files: list[str] = field(default_factory=list)
    library_unverified: list[str] = field(default_factory=list)
    library_licence_breaches: list[str] = field(default_factory=list)
    library_claim_gaps: list[str] = field(default_factory=list)
    library_tris_total: int = 0
    library_bytes_total: int = 0
    acceptance_expected: int = 0
    acceptance_met: int = 0
    acceptance_unmet: int = 0
    acceptance_unevaluated: int = 0
    acceptance_blocking: int = 0
    acceptance_reviewed: bool = False     # a report exists and answers *these* criteria
    acceptance_path: str = ""
    diff_text: str = ""
    changed_code: int = 0
    assets_added: int = 0
    assets_with_provenance: int = 0

    @property
    def green(self) -> bool:
        return bool(self.verify_tool) and bool(self.verdict.strip())

    @property
    def has_tests(self) -> bool:
        return (self.tests_passed + self.tests_failed) > 0


_TALLY = [
    # Every shape a real harness has been seen to print. A tally we fail to read is a feature we
    # wrongly call untested, so this list errs towards matching more.
    (re.compile(r"(\d+)\s+(?:tests?|assertions?|scenarios?)\s+passed", re.I), "passed"),
    (re.compile(r"\b(?:passed|passing|ok|succeeded)[:\s=]+(\d+)", re.I), "passed"),
    (re.compile(r"\b(\d+)\s+(?:passed|ok|succeeded)\b", re.I), "passed"),
    (re.compile(r"\b(?:failed|failures|failing)[:\s=]+(\d+)", re.I), "failed"),
    (re.compile(r"\b(\d+)\s+(?:failed|failures|failing)\b", re.I), "failed"),
]
_METRICS = [
    (re.compile(r"\bfps[:=\s]+([0-9.]+)", re.I), "fps"),
    (re.compile(r"\bframe[\s_-]?time[:=\s]+([0-9.]+)", re.I), "frame_ms"),
    (re.compile(r"([0-9.]+)\s*ms\s*(?:frame|avg)", re.I), "frame_ms"),
    (re.compile(r"draw[\s_-]?(?:calls?|primitives)[:=\s]+([0-9.]+)", re.I), "draw_calls"),
]


def parse_verdict(text: str) -> tuple[int, int]:
    """Pull a test tally out of a captured verdict. No tally ⇒ (0, 0) ⇒ that is a failure."""
    passed = failed = 0
    for rx, which in _TALLY:
        for m in rx.finditer(text or ""):
            n = int(m.group(1))
            if which == "passed":
                passed = max(passed, n)
            else:
                failed = max(failed, n)
    return passed, failed


def parse_metrics(text: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for rx, key in _METRICS:
        m = rx.search(text or "")
        if m:
            try:
                out.setdefault(key, float(m.group(1)))
            except ValueError:
                pass
    return out


@dataclass
class Scorecard:
    bar: str = "slice"
    score: int = 0
    possible: int = 0
    passed: list[str] = field(default_factory=list)
    breaches: list[str] = field(default_factory=list)     # blocking
    notes: list[str] = field(default_factory=list)        # non-blocking (aaa, assessment mode)
    #: every gate that *applied*, in the order assess() reached them, `*` marking the craft-only
    #: ones. Kept so a brief can publish the bar's demands without a second list of gate names
    #: somewhere else to go stale (see QualityBar.demands).
    gates: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.breaches

    def line(self) -> str:
        pct = (100.0 * self.score / self.possible) if self.possible else 0.0
        bits = [f"bar[{self.bar}] {self.score}/{self.possible} ({pct:.0f}%)"]
        if self.breaches:
            bits.append("BLOCKED: " + "; ".join(self.breaches[:3]))
        if self.notes:
            bits.append("below AAA bar: " + "; ".join(self.notes[:3]))
        return "  ".join(bits)


class QualityBar:
    def __init__(self, bar: str = "slice", *, min_fps: float = 55.0, max_frame_ms: float = 20.0,
                 max_draw_calls: float = 400_000.0, require_frame_for_visual: bool = True,
                 min_frame_bytes: int = 4096, blocking: str = "slice",
                 min_polish: int = 3, require_asset_budget: bool = True,
                 require_lighting: bool = True, require_playtest: bool = True,
                 require_rules: bool = True, require_causal: bool = True):
        self.bar = (bar or "slice").lower()
        self.min_fps = min_fps
        self.max_frame_ms = max_frame_ms
        self.max_draw_calls = max_draw_calls
        self.require_frame_for_visual = require_frame_for_visual
        self.min_frame_bytes = min_frame_bytes
        self.blocking = (blocking or "slice").lower()      # which gates can stop a commit
        self.min_polish = int(min_polish)
        self.require_asset_budget = require_asset_budget
        self.require_lighting = require_lighting
        self.require_playtest = require_playtest
        #: A 2D project with no designed rules is not a broken one: this bar flag exists for the same
        #: reason `require_playtest` does — a gate that does not apply to the thing must not be able to
        #: fail it, and it is a constructor argument, never a string a model can pass.
        self.require_rules = require_rules
        #: same reason for the counterfactual lane: the gate only applies when the design actually
        #: stated a causal claim (`causal_claims_expected`), so an un-hypothesised game is not failed
        #: for missing a measurement nobody asked for — it is *told* it has no explanation.
        self.require_causal = require_causal

    # ---------------------------------------------------------------- assess
    def assess(self, ev: Evidence, feature_visual: bool = False) -> Scorecard:
        sc = Scorecard(bar=self.bar)

        def check(name: str, ok: bool, fail_text, *, aaa: bool = False, applies: bool = True):
            """`fail_text` may be a callable: it is only rendered on a failure. Building those
            strings eagerly formats metrics that are legitimately None — which is exactly how
            this gate first crashed, on a *passing* check."""
            if not applies:
                return
            sc.possible += 1
            sc.gates.append(name + ("*" if (aaa and self.bar != "aaa") else ""))
            if ok:
                sc.score += 1
                sc.passed.append(name)
                return
            text = fail_text() if callable(fail_text) else fail_text
            if aaa and self.bar != "aaa":
                sc.notes.append(text)
            else:
                sc.breaches.append(text)

        check("verify", ev.green, "no green verify pass was captured")
        check("tests", ev.has_tests and ev.tests_failed == 0,
              (lambda: "no test tally (zero tests passing is not green)") if not ev.has_tests
              else (lambda: f"{ev.tests_failed} failing tests"),
              applies=ev.changed_code > 0 or ev.has_tests)
        check("no-unfinished-markers", not self._markers(ev.diff_text),
              lambda: self._marker_report(ev.diff_text))
        # A frame is only *blocking* at the aaa bar: `_needs_art()` is a keyword heuristic, and a
        # guesser should not have veto power over commits — it would stall the factory on features
        # that merely mention the word "look". At aaa it is a hard gate, which is the point.
        check("frame", bool(ev.frame_path) and ev.frame_bytes >= self.min_frame_bytes,
              "visual feature with no captured frame",
              aaa=True, applies=bool(feature_visual or self.bar == "aaa"))
        # The critique, not just the PNG: a 400 KB black screen passes a byte-size gate happily.
        # Absence of a review is blocking at the aaa bar only (same policy as the frame itself),
        # but a review that *says* blank/black/blocking is a breach at any bar — that is the case
        # where we looked and the honest answer was "nothing is rendering".
        check("frame-reviewed", bool(ev.frame_reviewed),
              "captured frame has never been reviewed (vision_inspect it before committing)",
              aaa=True, applies=bool((ev.frame_path and (feature_visual or self.bar == "aaa"))))
        check("frame-not-blank", not (ev.frame_blank or ev.frame_severity == "blocking"),
              (lambda: "the reviewer saw a blank/black frame" if ev.frame_blank
                       else f"the frame review came back severity={ev.frame_severity}"),
              applies=bool(ev.frame_path and ev.frame_reviewed))

        aaa_only = self.bar != "aaa"
        # Acceptance criteria are the one gate the *plan* wrote, so nobody gets to skip them by
        # not-looking. Both halves block at every bar when criteria were agreed for the feature:
        # absence of an answer is a breach (the same policy as the frame *review*, but stricter —
        # these words came from the roadmap, not from a keyword guesser), and so is an answer that
        # says the feature half-works. A `met: true` with no evidence string is not counted as met.
        check("acceptance", ev.acceptance_reviewed and ev.acceptance_unevaluated == 0
              and ev.acceptance_unmet == 0,
              (lambda: f"{ev.acceptance_unevaluated} of {ev.acceptance_expected} acceptance criteria "
                       f"were never answered") if ev.acceptance_unevaluated
              else (lambda: f"{ev.acceptance_unmet} of {ev.acceptance_expected} acceptance criteria "
                            "are not met (or were ticked without evidence)"),
              applies=ev.acceptance_expected > 0)
        check("acceptance-no-blocking", ev.acceptance_blocking == 0,
              lambda: f"{ev.acceptance_blocking} blocking defect(s) reported against the criteria",
              applies=ev.acceptance_expected > 0)
        check("fps", ev.fps is not None and ev.fps >= self.min_fps,
              (lambda: "fps not measured") if ev.fps is None
              else (lambda: f"fps {ev.fps:.1f} < {self.min_fps:.0f}"),
              aaa=aaa_only)
        check("frame-time", ev.frame_ms is None or ev.frame_ms <= self.max_frame_ms,
              lambda: f"frame time {ev.frame_ms:.1f}ms > {self.max_frame_ms:.0f}ms", aaa=aaa_only)
        check("draw-calls", ev.draw_calls is None or ev.draw_calls <= self.max_draw_calls,
              lambda: f"draw calls {ev.draw_calls:.0f} > {self.max_draw_calls:.0f}", aaa=aaa_only)
        # ---- AAA: the look target, judged from the frame; the asset budget, read from the bytes.
        # These are `aaa` gates: scored always, blocking only when the bar is `aaa`. Absence of the
        # measurement is the breach — a missing critique, a missing audit, an ungraded frame.
        check("asset-budget",
              (not self.require_asset_budget) or (ev.asset_audit_ran and ev.asset_audit_ok),
              (lambda: "the asset budget was never measured (run `assets_audit`)"
                       if not ev.asset_audit_ran
                       else "asset budget: " + "; ".join(ev.asset_breaches[:3])),
              aaa=aaa_only, applies=bool(feature_visual or self.bar == "aaa"))
        check("lighting-in-scene",
              (not self.require_lighting) or (ev.env_report_ran and ev.env_ok),
              (lambda: "the scene's lighting was never read back from the engine — run "
                       "godot_cli_environment(apply=true); an unlit scene is the single most common "
                       "reason a generated game looks generated"
                       if not ev.env_report_ran else
                       "the saved scene does not hold the lighting the target asked for: " +
                       (ev.env_summary or "; ".join(ev.env_mismatches[:3]) or
                        "the engine reported a mismatch between asked and measured")),
              # `applies`, not merely a true condition: a gate switched off for a 2D project must
              # not appear in `passed`, or disabling it would *add* a green claim nobody earned
              aaa=aaa_only,
              applies=bool(feature_visual or self.bar == "aaa") and self.require_lighting)
        applies_play = bool(feature_visual or self.bar == "aaa") and self.require_playtest
        check("playtest-ran",
              (not self.require_playtest) or ev.playtest_ran,
              lambda: ("the feel contract was never playtested — run godot_cli_playtest; hit-stop, "
                       "screenshake and sound-per-action are the parts no unit test and no frame "
                       "review can see"),
              aaa=aaa_only, applies=applies_play)
        check("feel-contract", (not self.require_playtest) or ev.playtest_ok,
              lambda: ("the playtest measured a feel the contract does not allow: "
                       + ", ".join(ev.playtest_failed[:4]) + f"  ({ev.playtest_summary})"),
              aaa=aaa_only, applies=applies_play and ev.playtest_ran)
        check("feel-no-unevidenced",
              (not self.require_playtest) or not ev.playtest_unevidenced,
              lambda: ("feel promises nobody could evidence: "
                       + ", ".join(ev.playtest_unevidenced[:4])
                       + "  — the Dummy audio driver reports play() without mixing anything, so only "
                         "the game's own GBFeel.sfx() says which action made which sound; wire it "
                         "rather than hoping the bar looks the other way"),
              aaa=aaa_only, applies=applies_play and ev.playtest_ran)
        # ---- the logic gates: a rule an instrument broke is not a shippable defect -------------
        # Deliberately *not* aaa-only: "the score can fall", "food landed inside the snake" and "the
        # lose state is unreachable" are honesty facts about a game, not polish. They apply only when
        # the lane ran, so a feature that was never spec-checked cannot be failed by an empty list --
        # and at `aaa`, not running it is itself the breach.
        check("rules-falsified", not ev.spec_failed,
              lambda: ("a rule the design promised was falsified by a seeded playtest: "
                       + ", ".join(ev.spec_failed[:4])
                       + (f"  (seed {ev.spec_seed}, repro in .gamebuilder/counterexamples.jsonl)"
                          if ev.spec_failed else "")),
              # No `aaa=` here on purpose: `aaa_only` makes a gate *advisory* below the AAA bar, and a
              # measured-broken rule is an honesty fact. Advisory is right for the absence gate below,
              # and wrong for this one.
              applies=bool(ev.spec_ran and ev.spec_rules))
        check("rules-measured",
              bool(ev.spec_ran and ev.spec_rules) and not ev.spec_unevidenced,
              lambda: (("rules nobody could measure: " + ", ".join(ev.spec_unevidenced[:4])
                        + "  — the game never reported those facts, so the lane learned nothing; "
                          "silence is not a pass")
                       if (ev.spec_ran and ev.spec_unevidenced) else
                       ("the game's logic has never been falsified against the design — run "
                        "godot_cli_spec: an unpoliced game is not a correct one")),
              aaa=aaa_only,          # advisory below the AAA bar; at `aaa`, absence is a breach
              applies=bool(self.bar == "aaa" and self.require_rules))
        # ---- the causal gates: an explanation an intervention broke is not a shippable story ----
        # The paper's §3.3 in two lines: a model that only ever fits observations never learns which
        # variables are responsible; the instrument that does it is the controlled perturbation. So a
        # claim the box *measured broken* blocks at every bar, and the chip/feed/ledger all read this
        # one verdict rather than re-deciding it ("two voices, one fact").
        check("causal-claims-repeatable",
              not ev.causal_flaky and not ev.causal_instrument_faults,
              lambda: ("explanation(s) the loop believed were asked more than once and did not answer "
                       + "the same way: "
                       + ", ".join(ev.causal_instrument_faults[:3] or ev.causal_flaky[:3])
                       + ("  (same seed, same bytes, two answers — the gauge, not the game, is what "
                          "contradicts itself; re-run godot_cli_perturb and treat the answer as "
                          "unknown until one number survives)"
                          if ev.causal_instrument_faults else
                          "  (held under one schedule, falsified under another — a cause that depends "
                          "on which keys happened to be pressed has not been shown to be a cause)")),
              # No `aaa=` on purpose, for the reason the other honesty gates have none: a claim nobody
              # can repeat is not a measured cause, and calling that polish would ship it.
              applies=bool(ev.causal_ran and ev.causal_claims
                           and (ev.causal_flaky or ev.causal_instrument_faults)))
        check("observable-contradicted", not ev.causal_conflicted,
              lambda: ("two instruments gave two answers for " + ", ".join(ev.causal_conflicted[:4])
                       + " — the game reports one number and its own node holds another. The loop will "
                       + "not judge a cause on a fact its own instrument contradicts; make the reported "
                       + "value the field the node holds (or stop reporting a copy of it)"),
              # No `aaa=` on purpose, for the same reason a falsified explanation has no `aaa=`: an
              # unverifiable fact is an honesty fact, and `inconclusive` is not a pass either.
              applies=bool(ev.causal_ran and ev.causal_claims))
        check("causal-claims-falsified", not ev.causal_refuted,
              lambda: ("an explanation the design relies on was falsified by a controlled "
                       + "perturbation: " + ", ".join(ev.causal_refuted[:4])
                       + (f"  (seed {ev.causal_seed}, both arms and the read-back in "
                          f"{ev.causal_path or '.gamebuilder/perturb/'})"
                          if ev.causal_seed else "")),
              # No `aaa=` on purpose: an explanation measured broken is an honesty fact, not polish.
              applies=bool(ev.causal_ran and ev.causal_claims))
        self._rule_observability_gate(ev, check)
        self._observability_gate(ev, check)
        check("causal-claims-tested",
              bool(ev.causal_ran and ev.causal_claims) and not ev.causal_unmeasured,
              lambda: (("claims nobody could test: " + ", ".join(ev.causal_unmeasured[:4])
                        + ((" — cut short by the frame budget: "
                            + ", ".join(ev.causal_censored[:3])
                            + " were still moving at the last sampled frame, so the run is too short to "
                              "accuse anything (ask for more frames); ")
                           if ev.causal_censored else "")
                        + " — either the game never reported the observable, or the lever could not "
                          "be moved, or the observable never left one value anywhere in the experiment "
                          "(no positive control), so nothing was learned about them")
                       if (ev.causal_ran and ev.causal_unmeasured) else
                       ("the loop has never intervened on this game to see what moves — run "
                        "godot_cli_perturb: a game nobody has asked a question about is unexplained, "
                        "not understood")),
              aaa=aaa_only,
              # Published and *said* at both bars (a note below AAA, a breach at it): an author who was
              # told the design promises three explanations should also be told when two of them could
              # not be measured, even on a `slice` feature whose commit is not stopped by it.
              applies=bool(self.require_causal
                           # Only a promise can be unkept: with no causal claim in the design there is
                           # no measurement to have skipped, and refusing here would be a wall nobody
                           # can climb (rule 19). The absence is *said* by the plan and the objective.
                           and bool(ev.causal_claims_expected or ev.causal_claims)))
        check("asset-hygiene",
              ev.pbr_materials >= ev.materials or not ev.materials,
              (lambda: f"{ev.materials - ev.pbr_materials} of {ev.materials} material(s) ship "
                       "untextured — flat colour is placeholder art, not a look (regenerate with "
                       "sculta_generate(textured=true, material_kind=…))"),
              aaa=aaa_only, applies=bool(ev.asset_audit_ran and ev.materials))
        # ---- the architecture lane. Two gates, both charged to *untested work*: neither is in the
        # commit veto, because a document the loop failed to write or failed to keep current is the
        # loop's own gap, and rule 30's lesson applies — honesty machinery that stops shipping over a
        # bug in the loop's own paperwork is just a new way to stop completing features.
        check("architecture-documented",
              bool(ev.arch_ran and ev.arch_ready),
              (lambda: "the module contract has not passed its four reviews — "
                       + (ev.arch_summary or "nobody has reviewed it")
                       + ' — run arch_status(action="gates") for the defects; the loop re-drafts at '
                         "each feature boundary and keeps building meanwhile (an unready document "
                         "is not a licence to improvise an interface)"),
              aaa=aaa_only,
              # Only a promise can be unkept: with no production plan there was no architecture
              # promised, and refusing here would be rule 19's wall with nobody on the other side.
              applies=bool(ev.arch_expected))
        check("architecture-drift", not ev.arch_drift,
              (lambda: f"the code and the module contract disagree ({len(ev.arch_drift)} row(s)): "
                       + "; ".join(ev.arch_drift[:4])
                       + " — fix the code, or `arch_amend` with these rows as `evidence`; a state "
                         "value two scripts can each write is how a score gets clobbered, and a "
                         "module the scan cannot find is a feature that was never implemented"),
              aaa=aaa_only, applies=bool(ev.arch_ran))
        # ---- the ADR lane: the decision had to exist before the code did ------------------
        # Two gates on two different bars, and the reason is climbability (rule 19: a refusal that
        # cannot be satisfied is a bug report, not a retry).
        #
        # `adr-missing` blocks at **both** bars, with no `aaa=` — recording the decision is always
        # still possible: the repair pass can `adr_write` the choice it already made, with the evidence
        # it has. That converts "no paper" into "late but honest paper", which the slice bar ships and
        # the aaa bar does not. The ladder is therefore "say why", then "say it before you build".
        check("adr-missing", not (ev.adr_missing or ev.adr_unknown),
              (lambda: ("the decision register could not be read, so nothing in this diff is credited "
                        "with a decision behind it — fix or remove the unreadable record(s) under "
                        "`.gamebuilder/adr/`") if ev.adr_unknown else
                       (lambda: f"{len(ev.adr_missing)} file(s) changed with no accepted decision: "
                                + ", ".join(ev.adr_missing[:4])
                                + " — `adr_write(title, decision, affects=[…])` for each: the code is "
                                  "on disk and nobody has written down why the project is shaped this "
                                  "way"))(),
              # `applies` is a fact about the diff, not about a config knob: no code changed, nothing
              # was owed. The switch that turns the *gate* off lives in the factory (`adr_expected`).
              applies=bool(ev.adr_expected and ev.changed_code))
        check("adr-after-the-fact", not ev.adr_after_the_fact,
              lambda: (f"{len(ev.adr_after_the_fact)} file(s) were decided AFTER their own bytes "
                       "existed: " + ", ".join(ev.adr_after_the_fact[:4])
                       + " — a decision dated after the code is a caption, not a decision; write it "
                         "before the first `fs_write`, or supersede it with a record that says what "
                         "changed since"),
              # `aaa`: the bytes already exist, so the only honest readings of this complaint are "pay
              # for the paper now" (which the slice bar allows) and "do it properly next time" — which
              # is what an AAA project is being held to. Blocking the default bar with it would be
              # honesty machinery stopping a ship over the loop's own late paperwork (rule 30).
              aaa=aaa_only, applies=bool(ev.adr_expected and ev.changed_code))
        if ev.target_expected:
            check("look-target-reviewed", ev.target_stamp == ev.target_expected,
                  "the frame was judged against a different look target — re-run `vision_inspect` "
                  "after any change to the art bible",
                  aaa=aaa_only, applies=bool(ev.frame_reviewed))
            check("look-target-palette", ev.palette_ok is True,
                  "the frame does not match the agreed palette", aaa=aaa_only)
            check("look-target-lighting", ev.lighting_ok is True,
                  (lambda: "the frame is flat-lit against the bible's key:fill requirement"
                           if ev.lighting_ok is False else
                           "lighting was never judged against the target"), aaa=aaa_only)
            check("look-target-readability", ev.readability_ok is True,
                  "the frame fails the readability rules (silhouette, HUD contrast, text size)",
                  aaa=aaa_only)
            check("look-target-polish", ev.polish is not None and ev.polish >= self.min_polish,
                  (lambda: f"polish {ev.polish}/5 under the bar of {self.min_polish}"
                           if ev.polish is not None else "polish was never scored"), aaa=aaa_only)

        check("provenance", ev.assets_added == ev.assets_with_provenance,
              lambda: f"{ev.assets_added - ev.assets_with_provenance} asset(s) with no provenance",
              applies=ev.assets_added > 0)
        # ---- Borrowed assets. Three gates, all honesty gates (blocking at every bar), because what
        # they guard is not craft but *permission to ship*: a receipt that cannot be re-hashed, a
        # licence nobody allowed, an attribution nobody recorded. The claims gate is the craft case:
        # the catalogue's triangle count is a claim, and the file is the measurement.
        applies_lib = ev.library_vendored > 0
        check("library-provenance", not ev.library_unverified,
              lambda: ("vendored asset(s) the receipt cannot prove: "
                       + "; ".join(ev.library_unverified[:3])
                       + "  — re-vendor them (assets_vendor) instead of shipping bytes nothing "
                         "checked"),
              applies=applies_lib)
        check("library-license", not ev.library_licence_breaches,
              lambda: ("licence policy breached by "
                       + "; ".join(ev.library_licence_breaches[:3])
                       + "  — an unattributed CC-BY asset is a legal defect no test can catch; fix "
                         "docs/CREDITS.md or drop the asset"),
              applies=applies_lib)
        check("library-claims", not ev.library_claim_gaps,
              lambda: ("the catalogue and the bytes disagree: "
                       + "; ".join(ev.library_claim_gaps[:3])
                       + "  — replace the asset or decimate it; a budget built on numbers nobody "
                         "verified is not a budget"),
              aaa=aaa_only, applies=applies_lib)
        return sc

    def _rule_observability_gate(self, ev: Evidence, check) -> None:
        """At the `aaa` bar, a passed rule must be one the instrument could check.

        The last half of the theatre hole (rule 25): `godot_cli_spec` now samples the live node tree and
        judges `monotonic` / `conservation` / `forbidden_value` on the node's own value when a node holds
        it — but a rule whose subject exists only in a `GBSpec.report` call is still being passed on the
        author's transcript. At the top bar "the game never said otherwise" is not evidence that a rule
        held, so it is a breach; below it, a note, because the `slice` tier never promised an instrument
        and an unclimbable wall is rule 19's failure.

        Vacuous when nothing passed: `rules-measured` is the gate that punishes a game that reports
        nothing, and double-punishing the same absence would hide the useful sentence.
        """
        # `spec_passed_engine` counts rows whose own verdict says the sampler decided them; a rule
        # whose subject is a list (`distinct_members` on `report_list`) can never be node-read, so the
        # capture's own counts are what this gate reads rather than a re-derivation from names — and a
        # run that measured everything measurable passes with `passed_engine == passed` even while a
        # list-valued rule sits in the set. The fix, when the numbers disagree, is the same sentence:
        # hold the fact where the sampler can read it.
        passed = int(ev.spec_passed or 0)
        engine = int(ev.spec_passed_engine or 0)
        check("rules-observed",
              passed == 0 or int(ev.spec_passed_game or 0) == 0,
              lambda: (f"{int(ev.spec_passed_game or 0)} of {passed} rule(s) passed on facts the "
                       f"game reported about itself, with {engine} read off the node by the harness "
                       f"(seed {ev.spec_seed}, trials in "
                       f"{ev.spec_path or '.gamebuilder/spec/'}) — hold the fact in a node property "
                       f"the sampler can read (it walks the live tree each sampled frame) so the rule "
                       f"is measured rather than asserted"),
              aaa=True,
              applies=bool(self.require_rules and ev.spec_ran and ev.spec_rules))

    def _observability_gate(self, ev: Evidence, check) -> None:
        """At the `aaa` bar, a held cause must be measured off the node, not off the game's mouth.

        Why this is a gate at all: until `gb_spec.gd` grew a sampler, an *observable* was whatever a
        `GBSpec.report` call was handed — so a project could satisfy a causal claim by echoing the
        lever into a reporter, and the loop could ship "pitch_scale drives difficulty" on a number only
        the accused ever produced. Now the harness walks the live tree itself and stamps each verdict
        `observable_via`: `engine`/`engine-harnessed` is an instrument reading, `game` is a statement.

        `aaa=True` is the whole policy: a breach at the top bar, a note below it, because a jam of
        statements is still a jam but the `slice` tier never asked for an instrument. The fix is named
        and climbable — keep the fact where a node can hold it — and an empty held set is vacuously
        fine, since `causal-claims-tested` is the gate that punishes having measured nothing.
        """
        held = int(ev.causal_held or 0)
        engine = int(ev.causal_held_engine or 0)
        check("observable-provenance",
              held == 0 or engine >= held,
              lambda: (f"{held} explanation(s) held on facts the game reported about itself, with "
                       f"{engine} read off the node by the harness (seed {ev.causal_seed}, both arms "
                       f"in {ev.causal_path or '.gamebuilder/perturb/'}) — the game's account of its "
                       f"own numbers is a statement, not a measurement. Keep the fact in a node "
                       f"property the harness can sample (gb_spec.gd walks the live tree each sampled "
                       f"frame and records scalars under `Node/Path.property`), or report the same "
                       f"field the node holds"),
              aaa=True,
              applies=bool(self.require_causal and ev.causal_ran and ev.causal_claims))

    def demands(self, *, feature_visual: bool = False, criteria: int = 0,
                assets_added: int = 0, library_vendored: int = 0,
                target_expected: str = "") -> list[str]:
        """The gates this feature will be scored on, for an author who did the work.

        Computed by running :meth:`assess` on a *representative* evidence object rather than keeping
        a second list of gate names next to the real one: a published contract that has drifted from
        the bar is worse than no contract, because the author will have written code for it. The
        bar's `assess` stays the only thing that decides anything — this is a briefing, and the
        factory still refuses on the measured evidence.
        """
        probe = Evidence(verify_tool="probe", verdict="1 passed, 0 failed", tests_passed=1,
                         changed_code=1, acceptance_expected=int(criteria or 0),
                         frame_path="probe.png", frame_bytes=max(1, self.min_frame_bytes),
                         frame_reviewed=True, asset_audit_ran=True, materials=1,
                         assets_added=int(assets_added or 0),
                         library_vendored=int(library_vendored or 0),
                         # The causal gates are gated on the lane having run, so a probe that never
                         # intervened would publish a contract with the gates missing — and the author
                         # would write code against a list the real bar does not score. Same reasoning
                         # as `asset_audit_ran=True` above: this is the contract of a *complete* pass.
                         spec_ran=bool(self.require_rules), spec_rules=1 if self.require_rules else 0,
                         spec_passed=1 if self.require_rules else 0,
                         spec_passed_engine=1 if self.require_rules else 0,
                         causal_flaky=[], causal_instrument_faults=[],
                         # The architecture gates are published only for a run that could have read a
                         # document: a probe claiming `arch_ran` while nothing on disk had been read
                         # would publish a contract the real bar never scores, and the author would
                         # write code for a gate that does not exist.
                         arch_ran=True, arch_ready=True,
                         arch_expected=True, arch_drift=[],
                         # …and the decision register likewise: a probe that never owed a decision
                         # would publish a contract with the ADR gates missing, and an author
                         # coding to that list would be surprised at the commit.
                         adr_expected=True, adr_ran=True, adr_covered=1,
                         causal_ran=bool(self.require_causal),
                         causal_claims=1 if self.require_causal else 0,
                         causal_claims_expected=1 if self.require_causal else 0,
                         target_expected=str(target_expected or ""))
        return list(self.assess(probe, feature_visual=feature_visual).gates)

    @staticmethod
    def _markers(diff_text: str) -> list[str]:
        hits: list[str] = []
        for line in (diff_text or "").splitlines():
            if not line.startswith("+") or line.startswith("+++"):
                continue
            low = line.lower()
            for m in UNFINISHED_MARKERS:
                if m.lower() in low:
                    hits.append(m)
        return sorted(set(hits))

    @classmethod
    def _marker_report(cls, diff_text: str) -> str:
        hits = cls._markers(diff_text)
        return ("unfinished code shipped in the diff: " + ", ".join(f"'{h}'" for h in hits[:3])
                if hits else "")

    @classmethod
    def from_cfg(cls, cfg, bar: str | None = None) -> "QualityBar":
        q = getattr(cfg, "quality", None)
        g = getattr(cfg, "godot", None)
        return cls(
            bar or getattr(q, "bar", "slice"),
            min_fps=float(getattr(g, "min_fps", 55.0) if g else 55.0),
            max_frame_ms=float((getattr(g, "perf_budget_max", {}) or {}).get("FrameTime", 20.0)
                               if g else 20.0),
            max_draw_calls=float((getattr(g, "perf_budget_max", {}) or {}).get(
                "DrawCallsPrimitives", 400_000.0) if g else 400_000.0),
            blocking=getattr(q, "blocking", "slice") if q else "slice",
            # Switching the counterfactual lane off must switch its gates off too: a gate whose
            # instrument cannot run is a wall with no door (rule 19), and the absence stays said.
            require_causal=bool(getattr(getattr(cfg, "autopilot", None), "causal_lane", True)))
