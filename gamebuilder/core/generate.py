"""Where the robot factory gets its next idea when the queue is empty.

`core/stuck.py` answers "this feature is stuck"; this answers the worse question, **"there is nothing
left to do"**, which is the failure that ends unattended runs. A factory that runs 24 hours cannot
depend on someone feeding it a TODO list, and it must not invent work either — a feature nobody can
fail is a way of staying busy while shipping nothing.

So every proposal here comes from an *instrument that can fail it*: the offline scan
(`tools/godot_project.scan_project` — no engine, no GPU seat, no tokens), the art bible's targets, the
quality bar's own demands. Each rule states a measured absence ("no `[input]` section", "no
`tests/test_*.gd`", "no script mentions `GBFeel`") and names the pass that will be asked to prove the
absence is gone. Nothing here asks the model a thing; a model may *add* ideas upstream
(`Autopilot._plan_more`), but this is the floor that keeps a contended box converging instead of
looking dead.

Three properties are load-bearing and tested:

* **Measured or silent.** With nothing missing, `propose()` returns `[]`. A generator that always
  finds something to say is a wish machine, and every item it adds costs a role session and an
  engine pass.
* **Each item is enforceable.** No title, no verify command ⇒ refused, not queued. This is
  `core/production.py`'s enforceability-or-refusal rule applied to the backlog.
* **A gap is asked once.** The same measured absence may not be re-added every loop spin: the
  signature of a proposal is checked against every feature already on the ledger (including retired
  and done ones), so "no tests" cannot become a weekly job.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from ..tools import godot_project


def local_path(workspace: Path, ref: Any) -> Path:
    """Resolve a scanner key (`res://scripts/main.gd`, or a project-relative path) to a real file.

    The scan reports resources the way `project.godot` names them, and joining `res://…` onto a
    directory silently produces a path that exists nowhere — which reads exactly like "the project has
    no scripts" and would have the loop queue work it already did.
    """
    text = str(ref or "").strip().replace("\\", "/")
    for prefix in ("res://", "user://"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    p = Path(text)
    return p if p.is_absolute() else Path(workspace) / p

#: How many script files' text is read for the "does the game do X" facts. The scan already counted
#: them; this is only a keyword probe, and a 200-file project should not be slurped by a picker.
MAX_SCRIPTS_READ = 400
MAX_SCRIPT_BYTES = 200_000

_STOPWORDS = {"the", "a", "an", "for", "of", "to", "and", "in", "on", "its", "it", "is", "with"}


def signature(text: str) -> str:
    """A cheap canonical form for 'is this the same piece of work?'.

    Token-set equality on the words that carry meaning, so "Add pause support" and "pause support in
    the game" are the same ask. Deliberately not fuzzy: two features whose words overlap but whose
    nouns differ are different work, and merging them would silently drop one.
    """
    words = {w for w in re.findall(r"[a-z0-9_]+", str(text).lower()) if len(w) > 2 and w not in _STOPWORDS}
    return "|".join(sorted(words))


@dataclass
class Fact:
    """One measured absence, with the instrument that can close it."""

    key: str                       # stable id: "no-input-map"
    title: str
    detail: str
    verify: str                    # the command that decides it
    acceptance: str                # what a machine (or a human) would look at
    priority: int = 60
    evidence: str = ""             # the reading that made it a fact, for the brief and the ledger


@dataclass
class BacklogGenerator:
    """Turns a project on disk into the next pieces of work, or into nothing at all."""

    workspace: Path
    scan: Callable[[Path], Any] = godot_project.scan_project
    #: extra demands from the quality bar, e.g. {"aaa"} — asked for, never invented here
    demands: tuple[str, ...] = ()
    #: how many proposals one call may return (the queue still has an order and a budget of seats)
    batch: int = 4
    last_error: str = ""

    # ------------------------------------------------------------------ facts
    def _read_scripts(self, scan: Any) -> str:
        """Concatenate a bounded amount of GDScript for keyword facts. Offline, capped, never raises."""
        chunks: list[str] = []
        scripts = getattr(scan, "scripts", {}) or {}
        paths = list(scripts.keys())[:MAX_SCRIPTS_READ] if isinstance(scripts, dict) else list(scripts)[:MAX_SCRIPTS_READ]
        for rel in paths:
            p = local_path(self.workspace, rel)
            try:
                if p.is_file():
                    chunks.append(p.read_text(encoding="utf-8", errors="replace")[:MAX_SCRIPT_BYTES])
            except OSError:
                continue
        return "\n".join(chunks)

    def facts(self) -> tuple[list[Fact], dict[str, Any]]:
        """The measured absences, plus the readings they came from (for the feed and the ledger)."""
        scan = self.scan(Path(self.workspace))
        counts = dict(getattr(scan, "counts", {}) or {})
        text = self._read_scripts(scan)
        problems = [p for p in (getattr(scan, "problems", []) or [])]
        errors = [p for p in problems if getattr(p, "severity", "error") == "error"]
        assets = list(getattr(scan, "assets", []) or [])
        has_project = bool(getattr(scan, "has_project", False))
        out: list[Fact] = []
        readings = {"has_project": has_project, "counts": counts, "errors": len(errors),
                    "assets": len(assets)}

        def missing_main() -> bool:
            ms = str(getattr(scan, "main_scene", "") or "").strip()
            readings["main_scene"] = ms
            if not ms:
                return True
            return not local_path(self.workspace, ms).is_file()

        if not has_project:
            # Not our lane: the ladder's REPAIR rung owns "there is no project to work in", because it
            # is a blocker on every other claim rather than a piece of work to schedule.
            return [], readings

        if missing_main():
            out.append(Fact(
                key="no-bootable-main-scene",
                title="Make the built game the one that boots",
                detail=("project.godot's application/run/main_scene does not resolve to a scene file, so "
                        "every screenshot and playtest is of a game that is not the one being built. Point "
                        "it at the real scene (or build that scene) and let the smoke pass decide."),
                verify="godot_cli_smoke",
                acceptance="a headless boot of the configured main scene reaches the game without error",
                priority=5))
        if not counts.get("input_actions"):
            out.append(Fact(
                key="no-input-map",
                title="Map the player's actions",
                detail=("project.godot has no [input] section, so nothing the player presses is an action "
                        "the game can read — and an un-mapped action is invisible to the playtest that is "
                        "supposed to prove the game is playable."),
                verify="godot_cli_playtest",
                acceptance="the playtest can press each mapped action and see the game respond",
                priority=10))
        if not counts.get("scripts"):
            out.append(Fact(
                key="no-scripts",
                title="Give the game its first script",
                detail="the project has no GDScript at all; scenes without code are a screenshot, not a game.",
                verify="godot_cli_test",
                acceptance="a test exercises the script's own behaviour and the test lane reports a tally",
                priority=15))
        tests = [k for k in (getattr(scan, "scripts", {}) or {})
                 if str(local_path(self.workspace, k)).replace("\\", "/").__contains__("tests/")
                 and str(k).endswith(".gd")]
        if counts.get("scripts") and not tests:
            out.append(Fact(
                key="no-tests",
                title="Author the test lane for what already exists",
                detail=("the project has scripts and no tests/test_*.gd, so every green verdict so far has "
                        "come from a boot that exits 0 whether or not anything works. Write the tests that "
                        "fail before you write the next feature."),
                verify="godot_cli_test",
                acceptance="godot_cli_test reports a non-zero test tally with zero failures",
                priority=20))
        if errors:
            first = errors[0]
            out.append(Fact(
                key=f"scan-error-{getattr(first, 'code', 'unknown')}",
                title=f"Fix the structural error: {getattr(first, 'code', 'unknown')}",
                detail=(f"the offline scanner reports {len(errors)} error(s); the first is "
                        f"{first.short()}. A boot can exit 0 on exactly this, which is why the scan is the "
                        f"instrument here."),
                verify="godot_cli_validate",
                acceptance="the offline scan reports zero errors for the project",
                priority=8))
        if "GBFeel" not in text and counts.get("scripts"):
            out.append(Fact(
                key="no-feel-layer",
                title="Give the game feel the playtest can measure",
                detail=("no script calls GBFeel, so hit-stop, shake and the sound edges the art bible asks "
                        "for are prose: the playtest samples Engine.time_scale and SFX edges and finds "
                        "nothing to sample."),
                verify="godot_cli_playtest",
                acceptance="the playtest records feel events (hit-stop, sfx edge) for a player action",
                priority=45))
        if not any(k in text for k in ("AudioStreamPlayer", "GBFeel.sfx")) and not _audio_assets(assets):
            out.append(Fact(
                key="no-audio",
                title="Put a sound behind the player's actions",
                detail=("nothing plays audio and no audio asset is imported, so a player acts and the game "
                        "says nothing. The headless run cannot hear, so the evidence is the game calling "
                        "GBFeel.sfx for the action — an unevidenced action is not a covered action."),
                verify="godot_cli_playtest",
                acceptance="GBFeel.sfx is recorded for each player action that should have one",
                priority=55))
        if "paused" not in text and counts.get("scripts"):
            out.append(Fact(
                key="no-pause",
                title="Make the game pausable",
                detail=("no script touches SceneTree.paused, so the run cannot be stopped mid-play and the "
                        "playtest's own pause check has nothing to verify."),
                verify="godot_cli_playtest",
                acceptance="is_paused() flips under the game's own pause action and the world stops",
                priority=60))
        if "user://" not in text and counts.get("scripts"):
            out.append(Fact(
                key="no-persistence",
                title="Remember the player's progress",
                detail=("nothing writes to user://, so quitting loses everything — the cheapest thing a "
                        "finished-feeling game does and the easiest to forget."),
                verify="godot_cli_test",
                acceptance="a test writes a value, reloads the state, and reads the same value back",
                priority=70))
        if not _has_ui(scenes_text(scan, self.workspace)) and counts.get("scenes"):
            out.append(Fact(
                key="no-hud",
                title="Show the player what is happening",
                detail=("no scene contains a Control/Label, so score, state and the game-over screen exist "
                        "only in the code that computes them. A frame review is the instrument: the numbers "
                        "must be legible on screen, not merely present in a variable."),
                verify="godot_cli_screenshot",
                acceptance="a captured frame shows the score/state text, and vision review is current",
                priority=50))
        if "DirectionalLight3D" not in scenes_text(scan, self.workspace) and counts.get("scenes"):
            out.append(Fact(
                key="no-key-light",
                title="Light the scene to the look target",
                detail=("no scene carries a key light, so nothing about the look target is true however "
                        "good the textures are. Author it through gb_env.gd and believe only the read-back."),
                verify="godot_cli_environment",
                acceptance="the lighting read-back agrees with the art bible's plan (no mismatch)",
                priority=52))
        if getattr(scan, "orphans", None) or getattr(scan, "unreachable", None):
            n = len(getattr(scan, "orphans", []) or []) + len(getattr(scan, "unreachable", []) or [])
            out.append(Fact(
                key="orphans",
                title=f"Wire up or delete {n} unreachable file(s)",
                detail=("the scan finds scripts/scenes nothing loads. An unreferenced .tscn with a missing "
                        "resource exits 0 forever, so the box pays to build a fiction; either reach it or "
                        "remove it."),
                verify="godot_cli_validate",
                acceptance="the scan reports no orphans and no unreachable files",
                priority=75))
        return out, readings

    # --------------------------------------------------------------- proposals
    def propose(self, *, existing: Iterable[str] = (), limit: int | None = None) -> list[dict[str, str]]:
        """New features to queue, or an empty list. `existing` is every title already on the ledger."""
        have = {signature(t) for t in existing}
        facts, _readings = self.facts()
        wanted = limit if limit is not None else self.batch
        out: list[dict[str, str]] = []
        for f in sorted(facts, key=lambda x: (x.priority, x.key)):
            if not f.verify.strip() or not f.acceptance.strip():
                # Enforceability or refusal: an item nobody can fail is not work, it is activity.
                self.last_error = f"{f.key} has no verify command or acceptance test — refused"
                continue
            if signature(f.title) in have:
                continue
            have.add(signature(f.title))
            out.append({"title": f.title,
                        "detail": f"{f.detail}\n\nAcceptance: {f.acceptance}\n"
                                  f"Decided by: {f.verify}\n"
                                  f"Why now: measured absence {f.key}.",
                        "priority": int(f.priority), "origin": "robot", "verify": f.verify,
                        "acceptance": f.acceptance, "key": f.key})
            if len(out) >= max(0, int(wanted)):
                break
        return out

    def fingerprint(self) -> str:
        """What the project looks like to this generator, right now.

        The loop may only re-produce when this moves: otherwise the same measured absence is re-added
        every spin and the factory becomes a machine for generating work about itself.
        """
        facts, readings = self.facts()
        payload = ",".join(sorted(f.key for f in facts)) + "|" + repr(sorted(readings.items()))
        return hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()[:16]


def _audio_assets(assets: Iterable[Any]) -> bool:
    for a in assets or []:
        if str(a).lower().endswith((".ogg", ".wav", ".mp3", ".flac")):
            return True
    return False


#: Node classes that mean "a player can read something on screen". `Control` alone is not enough to
#: claim a HUD exists, so the fact is a keyword sweep of the scene text, and the *claim* is never made
#: from it: the absence is what is asserted, and the screenshot + vision review decides the work.
_UI_NODES = ("Control", "Label", "RichTextLabel", "ProgressBar", "Button", "CanvasLayer",
             "TextureRect", "LineEdit")


def _has_ui(text: str) -> bool:
    """True when some scene carries a Control-derived node.

    A .tscn line reads `[node name="Score" type="Label" parent="HUD"]`, so the `type=` attribute is the
    fact to read. Only the *absence* becomes work — claiming a HUD exists because the word appeared
    would be exactly the un-evidenced green the evidence gate exists to refuse.
    """
    return any(f'type="{n}"' in text for n in _UI_NODES)


def scenes_text(scan: Any, workspace: Path) -> str:
    """The .tscn files' text, bounded — enough to ask 'does any scene contain X' offline."""
    chunks: list[str] = []
    scenes = getattr(scan, "scenes", {}) or {}
    names = list(scenes.keys())[:200] if isinstance(scenes, dict) else list(scenes)[:200]
    for rel in names:
        p = local_path(workspace, rel)
        try:
            if p.is_file():
                chunks.append(p.read_text(encoding="utf-8", errors="replace")[:40_000])
        except OSError:
            continue
    return "\n".join(chunks)
