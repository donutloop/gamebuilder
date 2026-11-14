"""The feel contract, judged from measured frames — the last AAA claim that used to be a vibe.

`godot_cli_playtest` injects input through the engine and samples the running tree; this module turns
those samples plus the art bible's `feel` block into verdicts a gate can act on. It is separate from
the tool on purpose: the judgement has to be unit-testable offline and identical for the model reading
a chip and the quality bar refusing a commit.

The honesty rule is the same one the evidence ledger runs on. Each check comes back
`pass` / `fail` / **`unevidenced`**, and *unevidenced is not a pass*:

* things a headless engine can observe itself — time actually advancing, a hit-stop freeze, the camera
  kicking — are measured, so their absence is a `fail`;
* things it can only see *shallowly* — **sound**. Headless Godot runs the **Dummy** audio driver
  (`AudioServer.get_driver_name() == "Dummy"`, measured on 4.7.2 arm64): `AudioStreamPlayer.playing`
  *does* flip true for the length of a stream, which proves a `play()` call was accepted and nothing
  else — nothing is mixed, so nothing can show the clip was audible, non-silent, or the right sound for
  the action. So the recorder is the evidence and the play edge is corroboration: the game's own
  `GBFeel.sfx("jump")` says *which action made which sound*. A project that never wired the recorder
  gets `unevidenced` with the fix named — never a green tick because something somewhere started
  playing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

PASS, FAIL, UNEVIDENCED = "pass", "fail", "unevidenced"


@dataclass
class FeelContract:
    """The numeric half of the bible's `feel` block. Empty/zero means "not promised", not "free pass"."""

    hit_stop_ms: float = 0.0
    hit_stop_ms_max: float = 180.0
    sfx_per_player_action: int = 0
    shake_amplitude_max: float = 0.6
    shake_ms_max: float = 160.0
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "FeelContract":
        d = dict(d or {})

        def num(key: str, default: float) -> float:
            try:
                return float(d.get(key, default))
            except (TypeError, ValueError):
                return float(default)

        return cls(hit_stop_ms=num("hit_stop_ms", 0.0),
                   hit_stop_ms_max=max(num("hit_stop_ms_max", 180.0), num("hit_stop_ms", 0.0) * 2.0),
                   sfx_per_player_action=int(num("sfx_per_player_action", 0.0)),
                   shake_amplitude_max=num("shake_amplitude_max", 0.6),
                   shake_ms_max=num("shake_ms_max", 160.0),
                   raw=d)


@dataclass
class Check:
    name: str
    verdict: str
    measured: Any = None
    asked: Any = None
    why: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "verdict": self.verdict, "measured": self.measured,
                "asked": self.asked, "why": self.why}


def evaluate(facts: dict[str, Any], contract: FeelContract) -> dict[str, Any]:
    """Judge one playtest. `facts` is the harness's `GB_RESULT` payload (with `measured`)."""
    measured = dict(facts.get("measured") or {})
    events = list(facts.get("events") or [])
    injected = list(facts.get("actions_injected") or [])
    instrumented = bool(facts.get("instrumented"))
    checks: list[Check] = []

    if not contract.raw:
        # "nothing was agreed" and "everything passed" are different claims, and only one of them is
        # a green tick. At the AAA bar this breaches: an unlit, unfelt game cannot be shipped as AAA on
        # the strength of nobody having written the promises down.
        checks.append(Check("contract-agreed", UNEVIDENCED, None, None,
                            "no feel contract was agreed, so there was nothing to verify: the art "
                            "bible's `feel` block (hit_stop_ms, sfx_per_player_action, "
                            "shake_amplitude_max) has to say something before a playtest can judge it"))

    # --- did the run happen at all? -----------------------------------------------------------
    frames = int(measured.get("frames_pumped", facts.get("frames", 0)) or 0)
    proc = int(measured.get("process_frames", 0) or 0)
    checks.append(Check("frames-pumped", PASS if frames > 0 and proc > 0 else FAIL,
                        {"frames": frames, "process_frames": proc}, ">0",
                        "no frames were pumped — the scene never ran"
                        if not (frames > 0 and proc > 0) else ""))

    missing = [str(e.get("action", "?")) for e in events
               if str(e.get("name") or "") == "missing_action"]
    checks.append(Check("actions-exist", FAIL if missing else PASS, missing or None,
                        "every injected action exists in the InputMap",
                        "steps named actions the project does not have: " + ", ".join(missing)
                        if missing else ""))

    # --- hit-stop: observable, because freezing time is visible from the tree ----------------
    stall = float(measured.get("max_stall_ms", 0.0) or 0.0)
    if contract.hit_stop_ms > 0 and not injected and not facts.get("actions_available"):
        checks.append(Check("hit-stop", UNEVIDENCED, None, contract.hit_stop_ms,
                            "the project maps no player actions, so there was nothing to press and "
                            "no impact to freeze — `godot_cli_project_setting` adds an input map; a "
                            "game nobody can control cannot be felt at all"))
    elif contract.hit_stop_ms > 0:
        asked = contract.hit_stop_ms
        verdict = PASS if (asked * 0.5) <= stall <= contract.hit_stop_ms_max else FAIL
        why = ""
        if stall <= 0.0:
            why = ("no time-freeze was observed after the impact action — the contract promises a "
                   f"{asked:.0f} ms hit-stop, and an impact without one is the classic tell of a "
                   "prototype rather than a game")
        elif stall < asked * 0.5:
            why = (f"hit-stop measured {stall:.0f} ms against a promised {asked:.0f} ms — that is a "
                   "rounding error, not a freeze frame")
        elif stall > contract.hit_stop_ms_max:
            why = (f"the tree was frozen for {stall:.0f} ms (> {contract.hit_stop_ms_max:.0f} ms): "
                   "a freeze that long is a hang, not a beat — restore time_scale on an *unscaled* "
                   "timer")
        checks.append(Check("hit-stop", verdict, stall, asked, why))

    # --- screenshake: the ceiling is measurable; "did it shake at all" is not required ---------
    peak = max(float(measured.get("shake_peak", 0.0) or 0.0),
               float(measured.get("shake_peak_roll", 0.0) or 0.0))
    if contract.shake_amplitude_max > 0:
        if peak > contract.shake_amplitude_max:
            checks.append(Check("shake-budget", FAIL, peak, contract.shake_amplitude_max,
                                f"the camera moved {peak:.2f} in one frame, over the bible's "
                                f"{contract.shake_amplitude_max:.2f} budget — shake above this reads "
                                "as nausea, and it is the AAA tell players complain about first"))
        elif peak <= 0.0:
            checks.append(Check("shake-budget", UNEVIDENCED, peak, contract.shake_amplitude_max,
                                "the camera never moved during the run, so 'impacts shake the camera' "
                                "was neither proved nor disproved"))
        else:
            checks.append(Check("shake-budget", PASS, peak, contract.shake_amplitude_max, ""))

    # --- sound: not observable headless, so it rides on the game's own recorder ----------------
    wanted = max(0, int(contract.sfx_per_player_action))
    if wanted > 0:
        sfx = [e for e in events if str(e.get("name") or "") == "sfx"]
        actions = max(1, len(injected))
        if not instrumented:
            checks.append(Check("sfx-per-action", UNEVIDENCED, len(sfx), actions,
                                "no GBFeel recorder was present. The Dummy audio driver will happily "
                                "report playing=true without mixing a single sample, so a play edge "
                                "cannot say which action made which sound: call "
                                "`GBFeel.sfx(\"jump\")` beside the AudioStreamPlayer and re-run"))
        else:
            per = len(sfx) / float(actions)
            checks.append(Check("sfx-per-action", PASS if per + 1e-9 >= wanted else FAIL,
                                {"sfx_events": len(sfx), "actions": actions, "per_action": round(per, 2)},
                                wanted,
                                "" if per + 1e-9 >= wanted else
                                f"{len(sfx)} sound(s) across {actions} player action(s): an action with "
                                "no sound is an unfinished action, and no frame review will catch it"))
        # Corroboration only, and labelled as such: under the Dummy driver a play edge proves the
        # call, not the sound. It must never satisfy `sfx-per-action` above.
        if int(measured.get("audio_peaks", 0) or 0) > 0:
            checks.append(Check("audio-driver", PASS, measured.get("audio_peaks"), None,
                                "a playing=true edge was seen under the Dummy driver: proof that "
                                "play() was called, not that anything audible was mixed"))

    failed = [c for c in checks if c.verdict == FAIL]
    unev = [c.name for c in checks if c.verdict == UNEVIDENCED]
    summary = ", ".join(f"{c.name}={c.verdict}" for c in checks)
    return {"ok": not failed, "checks": [c.as_dict() for c in checks],
            "failed": [c.name for c in failed], "unevidenced": unev,
            "summary": summary, "measured": measured,
            "contract": {"hit_stop_ms": contract.hit_stop_ms,
                         "hit_stop_ms_max": contract.hit_stop_ms_max,
                         "sfx_per_player_action": contract.sfx_per_player_action,
                         "shake_amplitude_max": contract.shake_amplitude_max}}
