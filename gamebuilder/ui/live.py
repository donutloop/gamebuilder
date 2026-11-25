"""The live tail's vocabulary: what a running loop is *actually doing*, in one concrete line.

The cockpit could already answer "who holds the GPU" but not "what is the team doing". The difference
matters: `godot_cli_validate` is not an experience, and "building a feature" describes nothing. A
builder looking at a panel wants the specific thing — *writing `script/player.gd`*, *asking the engine
to check every script*, *the test suite came back 12/12* — because that is what tells them whether to
wait, go make tea, or come back and find a broken build.

So this file owns the words, and only the words:

* **concrete or it is not said.** Every sentence is built from the call's own arguments and the tool's
  own result (`script/player.gd`, `scene/main.tscn`, `12 passed`, `3 errors`). A row that could only
  come out as "working on it" is marked `technical` and keeps the tool's real name in the developer
  fold instead of dressing up as a sentence.
* **rendered on read, never on write.** `core/activity.py` stores facts; rewording here must not
  rewrite last night's journal, and a journal written by an older version still reads in today's prose.
* **plain words on the operator plane.** The same table discipline as `ui/guide.py`: the banned words
  stay in the developer fold, and the tail's sentences are written in the words a person uses.
* **never a verdict.** Nothing here decides anything. The `testable` block reports a state the
  offline scan and the captured engine pass already measured, and hands over the exact command line to
  run the checks yourself — engine passes stay a typed decision, not a button (AGENTS.md).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..core.activity import Activity, read_journal
from .guide import plain

#: how many tail rows the panel asks for
TAIL_ROWS = 60

#: the loop's own names for its roles, and what a person is told instead
ROLE_SAY = {
    "designer": "the designer", "engineer": "the engineer", "artist": "the artist",
    "qa": "the tester", "reviewer": "the reviewer", "author": "the writer",
}

#: what each tool call *is*, in the present tense. `"concrete|bare"`: the left side names the thing
#: the call is about (filled from `core/activity.brief_args`), the right side is what the screen says
#: when the argument is missing — so a row is either concrete or honest, never "the thing it is
#: holding". Every tool in the shipped registry must appear here, and every placeholder must be an
#: argument that tool really receives: `tests/test_ui_live.py` walks the live registry and the live
#: schemas and fails on either hole, because a missing entry silently degrades to jargon.
TOOL_SAY: dict[str, str] = {
    # --- files: the single most common thing a builder wants to see happening
    "fs_write": "writing {path}|writing a file",
    "fs_edit": "changing {path}|changing a file",
    "fs_read": "reading {path}|reading a file",
    "fs_append": "adding to the end of {path}|adding to a file",
    "fs_ls": "looking through {path}|looking through the project",
    "fs_find": "searching for {path}|looking for a file",
    "fs_grep": "searching inside {path} for the words you asked about|searching inside the project's files",
    "fs_mkdir": "making the folder {path}|making a folder",
    "docs_read": "reading the design notes in {path}|reading the design notes",
    "docs_write_gdd": "writing the design document ({path})|writing the design document",
    "docs_append": "adding a page to the design notes ({kind})|adding a page to the design notes",
    "docs_status": "checking the documents that exist",
    # --- the engine: the minutes-long ones, named like the engine thinks about them
    "godot_cli_validate": "asking the engine to check every script",
    "godot_cli_lint": "asking the engine to lint every script",
    "godot_cli_check_script": "asking the engine about {path}|asking the engine about a script",
    "godot_cli_test": "running the game's own test suite",
    "godot_cli_smoke": "booting the game to see whether it comes up",
    "godot_cli_import": "letting the engine import the assets",
    "godot_cli_screenshot": "taking a picture of {scene}|taking a picture of the game",
    "godot_cli_playtest": "playing {scene} with machine presses and measuring the frames|playing the game with machine presses and measuring the frames",
    "godot_cli_profile": "measuring the frame rate in {scene}|measuring the frame rate",
    "godot_cli_eval": "asking the engine a question about {scene}|asking the engine a question",
    "godot_cli_inspect": "looking inside {target}|looking inside the engine's own files",
    "godot_cli_audit": "auditing the whole project for broken references",
    "godot_cli_scene": "building the scene {scene}|building a scene",
    "godot_cli_new_project": "creating the project itself",
    "godot_cli_environment": "authoring the lighting and post-processing from the look you set",
    "godot_cli_project_setting": "changing {key} in the project settings|changing a project setting",
    "godot_cli_export": "building an export of the game",
    "godot_cli_status": "asking the engine what it is",
    "unity_cli_compile": "asking the Unity editor to compile the scripts",
    "unity_cli_test": "running the Unity test suite",
    "unity_cli_play": "running the game inside the Unity editor",
    "unity_cli_status": "asking the Unity editor what it is",
    # --- art
    "blender_cli_generate": "modelling {name} from scratch in Blender|modelling a shape from scratch in Blender",
    "blender_cli_generate_many": "modelling a batch of shapes in Blender",
    "blender_cli_inspect": "measuring {path} — triangles, materials, texture size|measuring a model — triangles, materials, texture size",
    "blender_cli_scene_info": "looking at the Blender scene",
    "blender_cli_status": "asking Blender what it is",
    "art_bible": "writing down the look you asked for",
    "art_status": "reading the look you asked for",
    "assets_search": "searching the free asset library for “{query}”|searching the free asset library",
    "assets_vendor": "bringing an asset into the project and checking where it came from",
    "assets_library": "listing what the asset library allows",
    "assets_audit": "measuring the art in the project — triangles, materials, texture size",
    "vision_inspect": "looking at {path} and judging what it actually shows|looking at a picture and judging what it shows",
    "vision_status": "checking whether the model can look at pictures",
    # --- git: the loop's own commits, named as commits
    "git_commit": "committing the work",
    "git_milestone": "committing “{title}” once the checks are green|committing the work once the checks are green",
    "git_add": "staging {path}|staging the changes",
    "git_diff": "reading back exactly what changed",
    "git_log": "reading the commit history",
    "git_status": "checking what has changed",
    "git_checkpoint": "saving a backup of the whole project",
    "git_checkpoints": "listing the backups",
    "git_rollback": "going back to the state saved as {to}|going back to a saved state",
    "git_gitignore": "writing the .gitignore",
    "git_lfs_enable": "turning on large-file storage",
    "git_push": "publishing the commit",
    # --- planning and memory
    "roadmap_add": "putting “{title}” on the plan|putting a feature on the plan",
    "roadmap_skip": "taking {feature_id} off the plan|taking a feature off the plan",
    "roadmap_done_report": "writing up what the finished feature achieved",
    "roadmap_status": "reading the plan",
    "memory_status": "checking how much room the box has",
    "memory_advice": "asking the box what it can start right now",
    "shell_run": "running a command through the shell",
    "shell_last": "re-reading the last command's output",
}

#: the small file-name-shaped arguments worth naming in a sentence, in priority order
_ABOUT_KEYS = ("path", "scene", "script", "name", "title", "query", "setting", "target", "key",
               "feature", "file", "filename", "asset", "node", "checkpoint", "message")

#: verdict words the tail uses instead of a bare ✓/✗, so the row says what happened
_FAIL_SAY = {
    "refused": "the sandbox refused it",
    "role-scope": "that is not this worker's job",
    "unknown-tool": "it asked for a step that does not exist",
    "needs-approval": "it needed your approval",
    "declined": "you declined it",
    "bad-arguments": "the step was sent half-written",
    "outside-jail": "it reached outside the project",
    "no-frame": "there was no picture to look at",
    "degenerate-frame": "the picture was blank",
    "not-an-image": "that file is not a picture",
    "unavailable": "the model for looking at pictures is not running",
    "timeout": "it took too long and was stopped",
    "no-bible": "no look has been set",
    "no-target": "the look has nothing to be measured against",
}


def role_say(role: str) -> str:
    key = str(role or "").strip().lower()
    return ROLE_SAY.get(key, key or "the loop")


def _about(about: dict[str, Any]) -> str:
    """The one argument that says what the call is about — a file, a scene, a name."""
    for key in _ABOUT_KEYS:
        val = about.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().strip("`")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return str(val)
    for val in about.values():
        if isinstance(val, str) and val.strip():
            return val.strip().strip("`")
    return ""


def _fill(template: str, about: dict[str, Any]) -> str | None:
    """Substitute the template, or `None` when it names an argument the call did not carry.

    Returning `None` rather than a filler phrase is the point: the caller then reaches for the
    sentence's bare form, so the tail says something plainer instead of something vaguer.
    """
    thing = _about(about)
    text = template
    for key in ("path", "about"):
        if "{" + key + "}" in text:
            text = text.replace("{" + key + "}", f"`{thing}`" if thing else "\u2026")
            if not thing:
                return None
    for key in ("scene", "script", "name", "title", "query", "setting", "target", "feature",
                "checkpoint", "message", "kind", "op", "only", "type", "key", "to"):
        if "{" + key + "}" in text:
            val = about.get(key)
            if not (isinstance(val, str) and val.strip()) and not isinstance(val, (int, float)):
                return None
            text = text.replace("{" + key + "}", f"`{str(val).strip()}`")
    return None if "{" in text else text


def activity_of(tool: str, about: dict[str, Any] | None = None) -> tuple[str, bool]:
    """What this call *is*, in the present tense. Returns (sentence, technical).

    `technical` means the sentence could not be made plain at all — the row then shows the tool's real
    name in the developer fold rather than pretending at a friendly vagueness.
    """
    about = about or {}
    template = TOOL_SAY.get(tool)
    if not template:
        return "", True
    concrete, _, bare = template.partition("|")
    for candidate in (concrete, bare):
        if not candidate:
            continue
        say = _fill(candidate, about)
        if say is not None:
            return say, False
    return "", True


def completion_of(tool: str, about: dict[str, Any], ok: bool, kind: str, head: str,
                  chip: str, dur_s: float) -> tuple[str, bool]:
    """The same call, in the past tense, with the measurement it produced.

    The chip is `ui/chips.chip` — the tool's own numbers (`tests 12/12`, `validate ✓ 0 errors`) — so
    the tail never invents a verdict the engine did not print, and an absent measurement stays a `?`.
    """
    doing, technical = activity_of(tool, about)
    tail = " ".join((head or "").split())[:110]
    if chip:
        tail = chip if len(chip) >= len(tail) or not tail else f"{chip} · {tail[:70]}"
    if not ok:
        why = _FAIL_SAY.get(str(kind or ""), "")
        said = f"{doing}: " if doing else f"`{tool}`: " if tool else ""
        detail = tail or why or "it did not work"
        return (f"{said}{detail}".strip(), technical or not doing)
    if not doing:
        return (f"`{tool}` finished — {tail}" if tail else f"`{tool}` finished"), True
    return (f"{doing} — {tail}" if tail else f"{doing} · done"), False


def _stamp(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts)) if ts else ""


def _row(rec: dict[str, Any], *, now: float) -> dict[str, Any] | None:
    """One journal record → one row of the tail. Rows the panel cannot say plainly are flagged."""
    kind = str(rec.get("kind") or "")
    ts = float(rec.get("ts") or 0.0)
    role = str(rec.get("role") or rec.get("beat_role") or "")
    base: dict[str, Any] = {"at": _stamp(ts), "ts": ts, "age_s": round(max(0.0, now - ts), 1),
                            "kind": kind, "role": role, "role_say": role_say(role) if role else "",
                            "mark": "note", "say": "", "code": "", "technical": False,
                            "tool": "", "chip": "", "dur_s": 0.0}

    if kind == "tool":
        tool = str(rec.get("tool") or "")
        about = rec.get("about") if isinstance(rec.get("about"), dict) else {}
        ok = bool(rec.get("ok", True))
        say, tech = completion_of(tool, about, ok, str(rec.get("fail_kind") or ""),
                                  str(rec.get("head") or ""), str(rec.get("chip") or ""),
                                  float(rec.get("dur_s") or 0.0))
        base.update({"mark": "ok" if ok else "bad", "say": say,
                     "code": " ".join(x for x in (tool, _about(about)) if x),
                     "technical": tech, "tool": tool, "chip": str(rec.get("chip") or ""),
                     "fail_kind": str(rec.get("fail_kind") or ""),
                     "dur_s": round(float(rec.get("dur_s") or 0.0), 2)})
        return base
    if kind == "tool_start":
        tool = str(rec.get("tool") or "")
        about = rec.get("about") if isinstance(rec.get("about"), dict) else {}
        say, tech = activity_of(tool, about)
        base.update({"mark": "run", "say": say or f"starting `{tool}`",
                     "code": " ".join(x for x in (tool, _about(about)) if x),
                     "technical": tech or not say, "tool": tool})
        return base
    if kind == "role_skipped":
        reason = str(rec.get("text") or "nothing for that role to do")
        base.update({"mark": "note", "note": reason,
                     "say": f"{role_say(str(rec.get('role') or ''))} was not needed — {reason}"})
        return base
    if kind == "role_start":
        title = str(rec.get("title") or "")
        base.update({"mark": "role", "note": title,
                     "say": f"{role_say(str(rec.get('role') or ''))} starts — "
                           f"“{title or 'no task written'}”",
                     "code": f"{rec.get('role')} · budget {rec.get('budget_s') or 0}s"})
        return base
    if kind == "role_end":
        ok = bool(rec.get("ok", True))
        bits = [f"{rec.get('turns', 0)} turns", f"{rec.get('tool_calls', 0)} steps",
                f"{float(rec.get('wall_s') or 0):.0f}s"]
        base.update({"mark": "ok" if ok else "bad", "note": str(rec.get("note") or ""),
                     "say": f"{role_say(str(rec.get('role') or ''))} finished — " + " · ".join(bits),
                     "code": " ".join(x for x in (str(rec.get("verify") or ""),
                                                  str(rec.get("note") or "")) if x)})
        return base
    if kind == "feature":
        team = ", ".join(role_say(r) for r in (rec.get("team") or []))
        base.update({"mark": "feature",
                     "say": f"feature {rec.get('seq', '?')} — “{rec.get('title') or '?'}”",
                     "code": f"{rec.get('id') or ''} · team: {', '.join(rec.get('team') or [])}",
                     "team": list(rec.get("team") or []), "team_say": team})
        return base
    if kind == "quality":
        breaches = [str(b) for b in (rec.get("breaches") or [])]
        base.update({"mark": "ok" if rec.get("ok") else "bad",
                     "say": (f"the checks passed — {rec.get('score')}/{rec.get('possible')} "
                             f"of {rec.get('bar') or 'the bar'}"
                             if rec.get("ok") else
                             f"{len(breaches)} check(s) still unmet: "
                             f"{'; '.join(breaches[:2]) or 'nothing was measured'}"),
                     "code": f"bar={rec.get('bar')} {rec.get('score')}/{rec.get('possible')}"})
        return base
    if kind == "result":
        ok = bool(rec.get("ok"))
        base.update({"mark": "ok" if ok else "bad",
                     "say": (f"“{rec.get('title') or '?'}” shipped"
                             if ok else f"“{rec.get('title') or '?'}” did not ship — "
                                        f"{rec.get('error') or rec.get('status') or 'no reason given'}"),
                     "code": str(rec.get("sha") or "")[:9]})
        return base
    if kind == "released":
        base.update({"mark": "ok", "say": f"committed {str(rec.get('sha') or '')[:9]}"
                                          + (f" → pushed {rec['pushed']}" if rec.get("pushed") else ""),
                     "code": str(rec.get("sha") or "")})
        return base
    if kind == "steer":
        base.update({"mark": "you", "say": f"you said: “{rec.get('text') or ''}”",
                     "code": f"to {rec.get('to') or 'whoever is next'}"})
        return base
    if kind == "stopped":
        base.update({"mark": "stop", "say": f"stopped — {rec.get('reason') or 'no reason given'}"})
        return base
    if kind == "run_end":
        base.update({"mark": "stop",
                     "say": f"the run ended — {rec.get('done', 0)} shipped, {rec.get('failed', 0)} "
                            f"did not ({rec.get('stop_reason') or rec.get('reason') or 'finished'})"})
        return base
    if kind == "run":
        base.update({"mark": "role", "say": f"a run started — “{rec.get('seed') or '?'}”",
                     "code": f"{rec.get('mode') or ''} · {rec.get('features') or 0} features"})
        return base
    if kind == "note":
        text = " ".join(str(rec.get("text") or "").split())
        if not text:
            return None
        base.update({"mark": "note", "say": text})
        return base
    return None


# ---------------------------------------------------------------------- "can I try it yet?"

@dataclass
class CheckCommand:
    """One thing the operator can type. A string, never a button: engine passes stay typed."""

    argv: str
    what: str


#: how many of the run's own committed lines the band shows
STREAM_ROWS = 24


_STAMP = re.compile(r"^\[\d{1,2}:\d{2}:\d{2}(?::\d{2})?\]\s*")


def _tone(text: str) -> str:
    """Say how a line should read, from the mark the feed printed — not from the front end guessing.

    The glyphs belong to the theme, so the panel is not the place to decide what is a warning; this
    lane writes them and this lane knows that `⚠ 4 same file rewritten 12×` is the sentence an
    operator most needs to see coloured.
    """
    head = text.lstrip("├│╰ \t")
    if head[:1] in ("✗", "✕", "☠") or "circuit breaker" in head or head.startswith("halted"):
        return "bad"
    if head[:1] == "⚠" or head.startswith("refused") or "blocked" in head[:24]:
        return "warn"
    if head[:1] in ("✓", "✔") or head.startswith("released"):
        return "ok"
    if head[:1] == "⚙" or head[:1] == "▸":
        return "work"
    return ""


def _collapse(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold a run of identical rows into one line with a count — the terminal's `×12` habit.

    A role that listed the project twelve times said so once in the terminal and twelve times in the
    panel, which pushed every other fact off the screen. Only *neighbouring* rows of the same kind,
    sentence and mark fold, so an interleaved `read → edit → read` still reads as three separate acts.
    The row keeps the newest timestamp and carries the oldest it swallowed, and its durations add up:
    twelve 0.1s calls and one 12s call are not the same information.
    """
    out: list[dict[str, Any]] = []
    for row in rows:
        if out and (out[-1]["kind"], out[-1]["say"], out[-1]["mark"]) == (
                row["kind"], row["say"], row["mark"]):
            prev = out[-1]
            prev["n"] = int(prev.get("n") or 1) + 1
            prev["then"] = row["at"]
            prev["dur_s"] = round(float(prev.get("dur_s") or 0.0)
                                  + float(row.get("dur_s") or 0.0), 2)
            continue
        out.append(dict(row, n=1))
    return out


def check_commands(ws: Path | str, *, scene: str = "") -> list[CheckCommand]:
    """The command line to check the build yourself — the panel does not run these, on purpose.

    `godot`, `snapshot` and the shell lane are `CLI_ONLY` in `ui/console.py`: a button that quietly
    boots the engine is how a UI ends up spending a GPU-hour on a hover. So the screen hands over the
    exact line instead, with the project directory already filled in.
    """
    d = str(ws)
    return [
        CheckCommand(f"gamebuilder godot test --dir {d}",
                     "run the test suite and print the tally"),
        CheckCommand(f"gamebuilder godot validate --force --dir {d}",
                     "re-run the engine's own checks (not the cached green)"),
        CheckCommand(f"gamebuilder godot playtest {scene or 'main.tscn'} --dir {d}",
                     "press the game's own keys and measure the frames"),
        CheckCommand(f"gamebuilder evidence --dir {d}",
                     "read every claim the loop has made, and re-check the files behind it"),
        CheckCommand(f"gamebuilder acceptance --dir {d}",
                     "what each feature agreed “done” would mean, and whether anything proved it"),
    ]


def testable_verdict(ws: Path | str, *, index: Any = None, records: list[Any] | None = None,
                     now: float | None = None) -> dict[str, Any]:
    """Has the loop reached something you can actually test — and how to test it.

    Built only from what was measured: the offline scan's script/scene/input counts, and the engine's
    own captured pass (its exit code and test tally, from the evidence record — never from the model's
    summary of it). Nothing is inferred from prose, and a state nobody probed is reported as unknown,
    not as reached.
    """
    ws = Path(ws)
    vals: dict[str, Any] = {}
    unknown: list[str] = []

    def value(metric: str) -> float | None:
        v = index.value(metric) if index is not None else None
        return v

    for metric in ("scripts", "scenes", "input_actions", "verify_exit", "tests_passing",
                   "structural_errors", "fps_measured"):
        v = value(metric)
        if v is None:
            unknown.append(metric)
        else:
            vals[metric] = v

    recs = [r for r in (records or []) if getattr(r, "feature", None) or getattr(r, "exit_code",
                                                                                 None) is not None]
    green = [r for r in recs if getattr(r, "green", False)]
    best = max(green, key=lambda r: int(getattr(r, "tests_passed", 0) or 0), default=None)

    project = (ws / "project.godot").is_file()
    has_scripts = vals.get("scripts", 0) if "scripts" not in unknown else 0
    has_scenes = vals.get("scenes", 0) if "scenes" not in unknown else 0
    has_input = (vals.get("input_actions", 0) or 0) >= 1 if "input_actions" not in unknown else False
    booted = "verify_exit" in vals and vals["verify_exit"] == 0 and "structural_errors" in vals \
        and vals["structural_errors"] == 0
    tests_green = (vals.get("tests_passing", 0) or 0) >= 1 if "tests_passing" not in unknown else False
    if best is not None and int(getattr(best, "tests_passed", 0) or 0) > 0:
        tests_green = True

    scene = ""
    if has_scenes and ws.is_dir():
        # the playtest command line needs a scene to press keys in; the file list is the honest
        # source (the scan already said how many there are), and `main.tscn` wins because that is
        # the name the templates and the lane both use
        shots = sorted(p for p in ws.rglob("*.tscn") if ".godot" not in p.parts)
        if shots:
            scene = next((p.name for p in shots if p.name.lower() == "main.tscn"),
                         shots[0].name)

    level = "nothing yet"
    if project:
        level = "there is a project"
    if project and has_scripts and has_scenes:
        level = "there is something to look at"
    if has_input:
        level = "you can control it"
    if booted:
        level = "it boots clean"
    if booted and tests_green:
        level = "you can test it"

    reached = booted and tests_green
    at = float(getattr(best, "ts", 0) or 0) if best else 0.0
    tally = ""
    if best is not None:
        p, f = int(getattr(best, "tests_passed", 0) or 0), int(getattr(best, "tests_failed", 0) or 0)
        tally = f"{p} passed" + (f", {f} failing" if f else "")
    why = ""
    if not reached:
        if not project:
            why = "there is no project on disk yet"
        elif not (has_scripts and has_scenes):
            why = ("nobody has counted the scripts and scenes yet" if "scripts" in unknown or
                   "scenes" in unknown else "it has no scene or script to run yet")
        elif not has_input:
            why = ("the game has no keys mapped yet, so there is nothing to play"
                   if "input_actions" not in unknown else
                   "nobody has read the engine's input map yet")
        elif not booted:
            why = "no clean engine pass has been captured — a green-looking build nobody booted is not one"
        else:
            why = ("no test has been captured passing yet" if "tests_passing" in unknown else
                   "the tests have not passed a captured run yet")

    return {"level": level, "reached": bool(reached), "why": why,
            "playable": bool(has_input),
            "play_note": "" if has_input else (
                "nothing moves yet — the engine's own key map is empty, so nobody can play it"
                if "input_actions" not in unknown else
                "nobody has read the engine's key map yet"),
            "tests": tally, "at": round(at, 2), "at_h": _stamp(at),
            "sha": (str(getattr(best, "sha", "") or "")[:10] if best else ""),
            "scene": scene, "commands": [c.__dict__ for c in check_commands(ws, scene=scene)],
            "unknown": unknown}


# ---------------------------------------------------------------------------- the payload

#: the tools whose refusal means a human has to type something: RISK-tier work is never automatic,
#: so this is the one state where the loop genuinely waits for the co-pilot
HUMAN_ONLY = frozenset({"needs-approval", "declined", "role-scope"})


def _mission(beat: dict[str, Any], rows: list[dict[str, Any]], now: float, *,
             remaining_hint: int = -1, phase: str = "idle") -> dict[str, Any]:
    """The run as a mission: who is driving, where it is going, and how it ends.

    The agent is the actor and the operator is the navigator, so this block answers the navigator's
    three questions — *what is it driving at*, *what is next*, *when does it stop on its own* — and
    never asks the human to perform a step the team is able to take itself.
    """
    run = beat.get("run") if isinstance(beat.get("run"), dict) else {}
    team = [str(t.get("role")) for t in (beat.get("team") or []) if isinstance(t, dict)] \
        or [str(x) for x in (beat.get("team") or [])]
    current = str(beat.get("role") or "")
    try:
        here = team.index(current) if current in team else -1
    except ValueError:
        here = -1
    next_up = [role_say(r) for r in team[here + 1:]] if here >= 0 else [role_say(r) for r in team]
    stop = ""
    feats = int(run.get("features") or 0)
    minutes = float(run.get("minutes") or 0.0)
    if feats and minutes:
        stop = f"after {feats} feature(s) or {minutes / 60:.1f}h, whichever comes first"
    elif feats:
        stop = f"after {feats} feature(s)"
    elif minutes:
        stop = f"after {minutes / 60:.1f} hours"
    else:
        stop = "when the plan is built, or when you tell it to wind down"
    decided = next((r for r in rows if r.get("kind") in ("quality", "result", "released")), None)
    # the agent drives; naming *which* of it is driving is the difference between a status light and
    # a sentence — and it is the same name the terminal feed commits, from the same beat
    driver = role_say(current) if current and phase == "running" else (
        "the team" if phase == "running" else "nobody")
    return {"driver": driver, "seed": str(run.get("seed") or ""),
            "objective": str((beat.get("feature") or {}).get("title") if isinstance(
                beat.get("feature"), dict) else "") or str(run.get("seed") or ""),
            "running_for": round(max(0.0, now - float(run.get("started") or now)), 1)
            if run.get("started") else 0.0,
            "will_stop_when": stop, "next_up": next_up,
            "features_asked": feats, "remaining": remaining_hint,
            "last_decision": (decided or {}).get("say", "")}


def _needs_you(rows: list[dict[str, Any]], ws: Path, *, now: float, window_s: float = 900.0) -> dict[str, Any]:
    """The one case where the loop stops and waits for a person — named, with the line to type.

    RISK-tier work is never auto-approved, and a scoped role cannot reach another role's tools, so a
    captured refusal of that kind is a real wait state. Saying nothing about it is how an unattended
    run looks "hung" while it is actually asking; saying it in a modal would be interrupting, which
    the panel may not do either.
    """
    for row in rows:
        if row.get("kind") != "tool" or row.get("mark") == "ok":
            continue
        if str(row.get("fail_kind") or "") not in HUMAN_ONLY:
            continue
        if now - float(row.get("ts") or 0.0) > window_s:
            continue
        return {"since": row.get("at") or "", "age_s": row.get("age_s", 0.0),
                "what": row.get("say") or "a step it is not allowed to take",
                "role_say": row.get("role_say") or "the loop",
                "tool": str(row.get("tool") or ""),
                "kind": str(row.get("fail_kind") or ""),
                "command": f"gamebuilder shell --dir {ws}"}
    return {}


def _files_named(rows: list[dict[str, Any]], ws: Path) -> list[str]:
    """Project-relative files the tail named that really exist — so a filename becomes clickable.

    Checked on disk rather than trusted from the log: a link to a file the run only *meant* to write
    would open an empty drawer, which is the small version of the fiction this whole lane is about.
    """
    out: list[str] = []
    for row in rows:
        for token in " ".join([str(row.get("code") or ""), str(row.get("say") or "")]).split():
            cand = token.strip("`“”\"(),.")
            if not cand or "/" not in cand and "." not in cand:
                continue
            if cand in out or len(cand) > 160 or cand.startswith(("/", "~", "..")):
                continue
            try:
                target = (ws / cand).resolve()
                target.relative_to(ws)
            except (ValueError, OSError):
                continue
            if target.is_file() and cand not in out:
                out.append(cand)
        if len(out) >= 40:
            break
    return out[:40]


def live_view(workspace: Path | str, *, limit: int = TAIL_ROWS,
              clock: Callable[[], float] = time.time, index: Any = None,
              records: list[Any] | None = None, stale_s: float = 6.0) -> dict[str, Any]:
    """Everything the live band shows, from the journal the run itself wrote.

    Absence is a state, not a zero: an idle panel says *nobody is running* and stops animating. A
    panel that pulses while nothing runs is the decorative lie this lane exists to avoid.
    """
    ws = Path(workspace).expanduser().resolve()
    now = float(clock())
    act: Activity = read_journal(ws, limit=limit * 3, clock=clock, stale_s=stale_s)
    beat = act.beat or {}
    # The run's own committed lines, newest first: the terminal transcript, stripped and clipped by
    # the writer. They are the stream; the sentence tail below is the same events re-spoken. Showing
    # both is deliberate — one is what the operator reads, the other is what the panel can label.
    stream = [_stream_row(rec) for rec in act.events
              if str(rec.get("kind") or "") == "line"][:STREAM_ROWS]
    rows = _collapse([r for r in (_row(rec, now=now) for rec in act.events) if r][:limit])

    phase, animate, headline, subline = "idle", False, "", ""
    waiting = str(beat.get("waiting") or "")
    wait_age = max(0.0, now - float(beat.get("wait_at") or now)) if waiting else 0.0
    role = str(beat.get("role") or "")
    tool = str(beat.get("tool") or "")
    about = beat.get("tool_args") if isinstance(beat.get("tool_args"), dict) else {}

    if not act.available and act.foreign:
        # checked before the idle branch: "Nothing is running" is a different claim from "this record
        # belongs to another project", and the second one is why the first is safe
        phase, headline = "foreign", "That record is from a different project"
        subline = act.why
    elif not act.available:
        phase, headline = "idle", "Nothing is running"
        subline = act.why or "press Start building and the team will begin"
    elif act.finished:
        phase, headline = "finished", "The run finished"
        last = next((r for r in rows if r["kind"] == "run_end"), None) or (rows[0] if rows else {})
        subline = str(last.get("say") or "nothing was written about how it ended")
    elif act.stale or act.pid_alive is False:
        phase, headline = "quiet", "The loop stopped answering"
        subline = (f"last heard from {act.age_s:.0f}s ago"
                   + (f" · process {act.pid} is gone" if act.pid_alive is False else "")
                   + (f" — it was {role_say(role)}: {activity_of(tool, about)[0] or tool}"
                      if tool else (f" — it was {role_say(role)}" if role else "")))
    elif act.running:
        phase, animate = "running", True
        doing, tech = activity_of(tool, about) if tool else ("thinking about what to do next", False)
        who = role_say(role)
        feature = str((beat.get("feature") or {}).get("title") or "") if isinstance(
            beat.get("feature"), dict) else ""
        headline = f"{who} {doing}" if doing else f"{who} is working"
        if tech:
            headline = f"{who} is running `{tool}`"
        subline = " · ".join(x for x in (f"“{feature}”" if feature else "",
                                         (f"{beat.get('turns', 0)} turns in"
                                          if beat.get("turns") else ""),
                                         (f"{beat.get('tokens', 0):,} tokens"
                                          if beat.get("tokens") else "")) if x)
        if not subline:
            subline = "no feature named in the record yet"
    else:
        phase, headline = "between", "Between two steps"
        subline = "the team is between role sessions — nothing is holding the box"

    team = _team_state(beat, rows)
    shot_rows, shot_reason, shot_count = _shots(ws)
    asked = int(((beat.get("run") or {}).get("features") if isinstance(beat.get("run"), dict)
                 else 0) or 0)
    shipped = sum(1 for r in rows if r.get("kind") == "released")
    remaining = max(0, asked - shipped) if asked else -1
    mission = _mission(beat, rows, now, remaining_hint=remaining, phase=phase)
    return {
        "available": bool(act.available), "phase": phase, "animate": bool(animate),
        "mission": mission, "needs_you": _needs_you(rows, ws, now=now),
        "files": _files_named(rows, ws),
        "progress": {"asked": asked, "shipped": shipped, "remaining": remaining},
        "headline": plain(headline), "subline": plain(subline),
        "role": role, "role_say": role_say(role) if role else "",
        "tool": tool, "tool_say": plain(activity_of(tool, about)[0]) if tool else "",
        "technical": bool(tool and activity_of(tool, about)[1]),
        "tool_age_s": round(act.since("tool_since", now), 1) if tool else 0.0,
        "role_age_s": round(act.since("started", now), 1) if role else 0.0,
        "beat_age_s": act.age_s, "stale": bool(act.stale), "pid": act.pid,
        "pid_alive": act.pid_alive,
        "counters": {"turns": int(beat.get("turns") or 0), "tokens": int(beat.get("tokens") or 0),
                     "chars": int(beat.get("chars") or 0), "queued": int(beat.get("queued") or 0),
                     "turn_cap": int(beat.get("turn_cap") or 0)},
        "feature": (beat.get("feature") if isinstance(beat.get("feature"), dict) else {}),
        "team": team,
        "waiting": ({"reason": waiting, "age_s": round(wait_age, 1),
                     "stale": wait_age > 15.0} if waiting else None),
        "tail": rows,
        "stream": stream,
        "quiet_rows": sum(1 for r in rows if r["mark"] == "note"),
        "testable": testable_verdict(ws, index=index, records=records or [], now=now),
        "shots": shot_rows, "shot_reason": plain(shot_reason), "shot_count": shot_count,
        "sources": list(act.sources),
        "watching": act.watching,
        "why": plain(act.why or ""),
        "torn": int(beat.get("_torn_lines") or 0),
    }


def _stream_row(rec: dict[str, Any]) -> dict[str, Any]:
    """One committed line as the panel prints it: the clock comes off the text (the row carries it),
    escapes are gone, and a tone is added so a warning does not read as wallpaper."""
    text = plain(" ".join(str(rec.get("text") or "").split()).strip())
    text = _STAMP.sub("", text)
    role = str(rec.get("role") or "")
    return {"at": _stamp(float(rec.get("ts") or 0.0)), "ts": float(rec.get("ts") or 0.0),
            "role": role, "role_say": role_say(role) if role else "",
            "mark": str(rec.get("mark") or ""), "text": text, "tone": _tone(text)}


def _shots(ws: Path, limit: int = 6) -> tuple[list[dict[str, Any]], str, int]:
    """The loop's own pictures of the game, newest first — with the caption the camera wrote.

    Read from the manifest the lane wrote, and re-checked against the bytes: a PNG that has been
    deleted or truncated since is reported as a failed shot with its reason, not as a picture. And a
    shot is labelled *looked at* only when vision reviewed exactly those bytes — the same currency
    rule the frame strip obeys, because a file existing is not the same fact as somebody seeing it.
    """
    from ..core.shots import caption, read_shots
    try:
        shots = read_shots(ws, limit=limit * 3)
    except OSError:
        return [], "the picture list could not be read", 0
    from ..core.vision import load_review, review_is_current
    rows: list[dict[str, Any]] = []
    reason = ""
    for s in shots:
        if not s.ok:
            reason = reason or (s.why or "")
            continue
        looked, verdict = False, ""
        try:
            looked = bool(review_is_current(ws / s.file))
            if looked:
                verdict = str((load_review(ws / s.file) or {}).get("verdict") or "")
        except OSError:
            looked = False
        rows.append({"file": s.file, "name": s.name, "at": round(s.at, 2), "at_h": _stamp(s.at),
                     "caption": plain(caption(s)), "bytes": s.bytes, "width": s.width,
                     "height": s.height, "feature": s.feature, "role": s.role, "moment": s.moment,
                     "looked": looked, "verdict": plain(verdict), "secs": s.secs})
        if len(rows) >= limit:
            break
    if not rows and not reason:
        reason = ("the loop has not taken a picture yet — it photographs the build once per feature, "
                  "after the check")
    return rows, reason, len(rows)


def _team_state(beat: dict[str, Any], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Who is on this feature, and which of them is up. Read from the run's own record."""
    team = [str(x) for x in (beat.get("team") or [])]
    if not team:
        for row in rows:
            if row.get("kind") == "feature" and row.get("team"):
                team = [str(x) for x in row["team"]]
                break
    current = str(beat.get("role") or "")
    closed = {str(r.get("role") or "") for r in rows if r.get("kind") == "role_end"}
    skipped = {str(r.get("role") or "") for r in rows if r.get("kind") == "role_skipped"}
    # one reason per role, newest first: why it was skipped beats what it said when it closed, which
    # beats the task it was given — a skip with no reason reads like a failure
    notes: dict[str, str] = {}
    for row in rows:
        who = str(row.get("role") or "")
        if not who or row.get("kind") not in ("role_skipped", "role_end", "role_start"):
            continue
        note = str(row.get("note") or "")
        if note and who not in notes:
            notes[who] = note
    out = []
    for name in team:
        state = "next"
        if name == current and current:
            state = "now"
        elif name in skipped:
            state = "skipped"
        elif name in closed:
            state = "done"
        out.append({"role": name, "say": role_say(name), "state": state, "note": notes.get(name, "")})
    return out
