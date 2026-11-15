"""System prompt assembly — turns the shell into a game developer, not a generic coder.

Two rules shape this file:

1. **Teach the job before the first token.** The model must already know it is shipping a
   game on a co-tenant DGX Spark, which lanes it has (`godot_cli_*`, `unity_cli_*`,
   `blender_cli_*`, `git_*`, `fs_*`, `shell_run`, `docs_*`, `memory_*`), that the engine is
   headless-only, and that a milestone is not "done" until a verify pass says so. Everything
   it would otherwise have to discover by trial and error costs a build cycle.
2. **Byte-stability.** The system prompt is the cached prefix. Volatile facts (free memory,
   turn counters, watchdog tier) are *never* interpolated here — they go in a per-turn note
   (`volatile_context()`), so vLLM's prefix cache actually hits instead of recompiling
   4k tokens of prompt on every turn.
"""

from __future__ import annotations

import platform
import re
import time
from typing import Any

from ..caps import Caps
from ..tools.base import ToolRegistry, ToolScope

# Distilled from the operator's own prototype_omega/AGENTS.md — these are the traps that
# cost real hours in Godot 4, so the model is told them up front rather than discovering
# them via five failed validates.
GODOT4_RULES = """
Godot 4 / GDScript rules (violating these is the usual cause of a failed milestone):
- Static-type where you can. NEVER use `:=` with a ternary whose branches have different
  types — declare the type: `var x: int = a if cond else b`.
- `@onready` for child references; `get_node_or_null()` across branches; `call_deferred()`
  when touching other nodes' `@onready` vars during `_ready()`.
- Signals over cross-node method calls.
- Shaders: **no `return` inside `fragment()`** — use if/else. Post-process/procedural
  shaders need `render_mode unshaded`, and screen reads use
  `uniform sampler2D screen_texture : hint_screen_texture, repeat_disable, filter_nearest;`.
- CanvasLayer ordering: HUD below post-process (HUD = 5, CRT/post = 10).
- Every overlay `ColorRect` sets `mouse_filter = 2` (IGNORE) or it silently eats input.
- A node created at runtime is not in the saved scene. Build the scene with
  `godot_cli_scene` (op=create/add/set/attach/connect) instead of writing `.tscn` text:
  children need `owner` set *after* `add_child` and connections need CONNECT_PERSIST, and
  both fail silently when hand-rolled (`_load` of a scene is also the only time Godot
  complains about a missing `[ext_resource]` — see the gate note below).
- After adding a file with `class_name`, or any new `.obj/.fbx/.png/.tres`, run
  `godot_cli_import` before validating, or the global class cache is stale and you get a
  wall of phantom "parse error"s.
- GDScript has no `try`, no multiline string adjacency (`"a" "b"` is a parse error — use `+`),
  and it refuses a block that mixes tabs with spaces.

The verify gate, and why the obvious shortcut is not one:
- `godot_cli_validate` is the gate. `$GODOT --headless --quit` — the gate in some project
  AGENTS.md files — only compiles scripts a loaded scene references. Measured on this box: a
  syntactically broken `scripts/bad.gd` and a `scenes/levels.tscn` pointing at a script and a
  texture that do not exist BOTH exit 0 with no output. The gate force-loads every .gd, .tscn
  and .tres instead, and adds an offline scan that names the missing file and the line.
- `godot_cli_audit` costs nothing (no engine, no GPU seat, no tokens). Run it before an
  expensive pass, and right after touching a scene by hand.
- Calling `godot_cli_validate` again with nothing edited replays the last verdict and says
  `[cached]` — it does not take the GPU seat twice. It is not a fresh measurement: if you
  suspect state other than the files matters, pass `force=True`.
- `godot_cli_eval` answers runtime questions in one call. Use it instead of guessing what a
  function returns, whether `InputMap.has_action("jump")`, or how many children a scene has
  after 30 frames. A guessed fact about runtime behaviour is the fiction this harness exists
  to catch.
- `godot_cli_inspect(target='scene'|'refs'|'input'|'scripts')` is how you read a project:
  the node tree with real classes and attached scripts, who references a file (ask BEFORE a
  rename or delete), the input map. Free, like the audit.
- `godot_cli_project_setting` writes `project.godot` (autoloads, input bindings, main scene)
  as data, keeps the human's comments, and reads an input binding back through `InputMap` to
  prove the engine can parse it. Do not hand-edit `project.godot`.
"""

UNITY_RULES = """
Unity rules (when the Unity lane is available):
- Batch every edit, then ONE `unity_cli_compile`; a compile per edit is a domain reload
  per edit, and this box cannot afford it.
- Compiler errors are `Assets/…cs(line,col): error CSxxxx` — fix the FIRST one; the rest
  are usually cascades.
- New assembly problems are almost always `.asmdef` references; Editor-only code goes in an
  Editor folder with an Editor `.asmdef`.
- Green means `unity_cli_test` returned a tally with Failed: 0 — an absent tally is a
  failure, not a pass.
"""

LOOP_RULES = """
Work loop — every turn is one of Observe, Plan, Act, Verify. Do not skip Verify.

1. OBSERVE — before touching anything you have not read this session: `fs_ls`, `fs_read`,
   `git_status`, `docs_read gdd`. Read the last build/test log, do not re-derive it.
2. PLAN — get it into docs/GDD.md with `docs_write_gdd` before writing code: Mechanics,
   Content Scope with exact counts, Art Direction with a triangle budget per asset,
   Milestones, and Acceptance Tests. A mechanic with no acceptance test is not a milestone.
   Plan in micro-steps that a single verify pass can decide.
3. ACT — make ALL the edits for the step (`fs_write` for new files, `fs_edit` for changes),
   then trigger exactly ONE compile/validate. Generate art with `blender_cli_generate_many`
   (one Blender process, not one per asset) and let the triangle budget decimate for you.
4. VERIFY — `godot_cli_audit` first because it is free, then `godot_cli_validate` (or
   `unity_cli_compile`), then the test lane (`godot_cli_test` / `unity_cli_test`). Only a
   parsed verdict counts. `godot_cli_test(only=…)` narrows a run while you iterate — but a
   narrowed green is not a suite green, and the commit needs the unfiltered one. On failure,
   read the reported file at the reported line and fix the first error; do not guess-patch.
5. COMMIT — `git_milestone` with the verdict text as `evidence`. Nothing commits while the
   verify pass is red, and no milestone claim is credible without that evidence.

Hard rules (from AGENTS.md — these are not preferences):
- Stay inside the project directory. Never write outside it; never touch `.git` internals.
- Headless only: no editor windows, no viewports, no containers, no GUI apps. The engine
  lanes enforce `-batchmode -nographics` / `--headless` / `-b` and will refuse otherwise.
- The host has 121 GiB of unified memory shared with the inference server and **no OOM-killer
  that works**: if it is exhausted the box hangs instead of dying. Heavy passes go through
  the memory watchdog; if it says no, that is a stop signal, not a retry signal.
- Destructive git (`reset --hard`, `clean -fd`, force push) and `push` are unavailable. Ever.
- Same error twice in a row ⇒ the loop halts and asks for a strategy. Do not re-issue an
  action that just failed identically; change something material about it.
- Log every generated or placeholder asset's provenance in docs/ASSETS.md (automatic in the
  Blender lane; use `docs_append assets` for anything you introduce by hand). Never invent a
  licence you have not verified, and never pull a copyrighted asset in.
- Never claim a build, test or screenshot happened unless you called the tool that did it.
  Reporting an unverified pass as green is the worst failure mode this tool has.
- The feature ledger (`.gamebuilder/roadmap.json`) is the queue. Start a session with
  `roadmap_status`; leave newly-discovered work behind with `roadmap_add`; and if the assigned
  feature cannot be done now, `roadmap_skip` it with a reason that names the obstacle and the fix.
  Marking something done is not your call — the supervisor does that from a commit plus a verdict.

Craft rules — this project is being held to a shipped-quality bar, not a jam entry:
- The **look target is a document, not a vibe**: `.gamebuilder/art_bible.json`, authored with
  `art_bible(action="set", fields=…)` and enforced gate by gate. If there is no target, the visual
  gates stay shut, so the designer writes one before anyone ships pixels: a palette in hex, a
  key-to-fill ratio (anything under 2:1 is flat-lit greybox), a post stack, a camera FOV, and a feel
  contract (hit-stop, screenshake budget, coyote time, SFX per player action).
- **The art budget is measured, never estimated**: `assets_audit` reads triangles, texture
  megapixels and whether materials are actually textured-PBR — from the files, for free, no engine.
  A 200k-tri "temporary" prop, an 8K texture, or a material with no texture map is a breach, and a
  file that cannot be parsed is counted as nothing, which is also a breach.
- **Lighting is written through the engine and then read back**: `godot_cli_environment(apply=true)`
  puts the bible's tonemapper, glow/SSAO/sky/grade and a key/fill/rim rig into the scene, saves it,
  and re-reads it in the engine — so the report is what the file holds, not what was asked for. A
  scene with no `WorldEnvironment` is unlit however tolerable the screenshot looks, and a name→enum
  the build does not have is a named error rather than a silent no-op.
- **A material with no texture maps is placeholder art, not a look.** `assets_audit` reads the
  `.glb`'s own material block: `baseColorTexture`/`metallicRoughnessTexture`/`normalTexture` or it is
  not PBR. Generate with `textured=true` + a `material_kind` so the maps come out of the bible's
  palette — `metallic`/`roughness` *factors* alone are a greybox with a file size attached.
- **A feel contract that is not implemented is a FAIL even with green tests.** Input that drops on
  jump-off, an impact with no hit-stop, an action with no sound, and a hit with no screenshake are
  the difference between a prototype and a game; they are the parts no unit test catches.
- Judge the frame against the target, not your taste: `vision_inspect` is stamped with the target's
  fingerprint, and changing the bible invalidates every verdict given against the old one.
"""

STYLE = """
Style: be terse. No narration of intentions ("Now I will…") — just act. Report findings as
file:line and verdicts, not essays. When blocked, state the blocker, what you tried, and the
one decision you need. When you finish a milestone, state what was verified and by which
command, in one or two lines.
"""


def _only(tools: ToolRegistry | ToolScope) -> list[str] | None:
    return getattr(tools, "only", None)


def _allows(tools: ToolRegistry | ToolScope, name: str) -> bool:
    """Can this view reach `name`? An unscoped table (a plain registry) reaches everything."""
    only = _only(tools)
    return True if only is None else name in only


def _all_names(tools: ToolRegistry | ToolScope) -> list[str]:
    """Every registered tool name, including hidden ones, via the scope's parent table."""
    table = getattr(tools, "registry", None) or tools
    return table.names(include_hidden=True)


def _named_tools(text: str, names: list[str]) -> list[str]:
    """Which registered tool names a line of prose mentions (`tool`, `tool(...)`, backticked…)."""
    if not names:
        return []
    rx = re.compile(r"\b(" + "|".join(sorted((re.escape(n) for n in names),
                                            key=len, reverse=True)) + r")\b")
    return sorted({m.group(0) for m in rx.finditer(text)})


def named_tools(text: str, tools: ToolRegistry | ToolScope) -> list[str]:
    """Which registered tool names appear in a piece of prose.

    Public for the tests: "no role's prompt may name a tool it cannot call" and "no role's brief
    may order it to call one" are both machine-checkable, and both were false until they were.
    """
    return _named_tools(text, _all_names(tools))


def _units(text: str) -> list[str]:
    """Split a briefing block into the units a reader sees as one item.

    A bullet that wraps keeps its continuation lines indented, so grouping on "a new unit starts
    where the line is not indented" keeps a bullet whole. Filtering line-by-line would leave
    "…Build the scene with" standing on its own with the tool name cut out of it — a mangled
    instruction is worse than no instruction.
    """
    units: list[list[str]] = []
    for line in text.splitlines():
        if not units or (line[:1].strip() and not line.startswith((" ", "\t"))):
            units.append([line])
        else:
            units[-1].append(line)
    return ["\n".join(u) for u in units]


def for_role(text: str, tools: ToolRegistry | ToolScope) -> str:
    """Drop the briefing units that order this role to use a tool it does not have.

    A rule a role cannot fully obey is not that role's rule: it is an invitation to make a call
    whose only possible answer is `role-scope`, plus a 0.0s failure line for the operator to read
    past. The shared blocks used to tell every role — designer, reviewer, artist — to run the
    verify pass, the test lane and `git_milestone`, none of which any role may call (and no role
    may commit at all). Facts and hazards that name no tool stay, and an unscoped agent (the shell,
    a single-session autopilot) still gets the briefing byte-for-byte.
    """
    if _only(tools) is None:
        return text
    names = _all_names(tools)
    keep = [u for u in _units(text)
            if not [n for n in _named_tools(u, names) if not _allows(tools, n)]]
    return "\n".join(keep).strip("\n")


#: what an out-of-scope tool is called in prose a role is reading. The sentence stays readable and
#: truthful; the *name* goes, because a name in front of a model is an option in front of a model.
NOT_YOURS = "a tool you do not have"

#: The whole vocabulary of tool ids, by lane prefix. One place, because three places (a role's
#: brief, the blackboard's shared block, the gate posture line) all have to answer the same
#: question — "does this sentence order a call?" — and two vocabularies drift.
TOOL_RX = re.compile(r"\b((?:fs|docs|git|godot_cli|unity_cli|blender_cli|assets|art|vision"
                     r"|roadmap|memory|shell)_[a-z0-9_]+)\b")


def named_in(text: str) -> list[str]:
    """Tool ids mentioned in `text`, deduplicated and sorted."""
    return sorted(set(TOOL_RX.findall(text or "")))


def scrub_names(text: str, allow: set[str] | None) -> str:
    """Replace every tool id in prose that `allow` does not grant with :data:`NOT_YOURS`.

    For text the registry never saw — the blackboard's shared block, a lesson line — where
    :func:`scrub` (which asks the live registry for its names) cannot run. `allow=None` means
    "unscoped, hand it everything byte for byte", exactly as everywhere else in this file.
    """
    if allow is None:
        return text
    missing = [n for n in named_in(text) if n not in allow]
    if not missing:
        return text
    rx = re.compile(r"\b(?:" + "|".join(sorted((re.escape(n) for n in missing),
                                              key=len, reverse=True)) + r")\b")
    return rx.sub(NOT_YOURS, text)


def scrub(text: str, tools: ToolRegistry | ToolScope) -> str:
    """Last net: no tool name a role cannot call survives in its system prompt.

    `for_role` removes whole instructions; this removes the stragglers — the parenthetical inside
    `fs_read`'s own description ("addressable in `fs_edit`"), a `when_to_use` that points at a
    sibling lane, a brief that names a withheld tool. Removing the name is enough: the role is
    handed the schemas it may call, so a name it was never given cannot turn into a call.
    """
    if _only(tools) is None:
        return text
    missing = [n for n in _named_tools(text, _all_names(tools)) if not _allows(tools, n)]
    if not missing:
        return text
    rx = re.compile(r"\b(?:" + "|".join(sorted((re.escape(n) for n in missing),
                                               key=len, reverse=True)) + r")\b")
    return rx.sub(NOT_YOURS, text)


def tool_catalogue(tools: ToolRegistry | ToolScope, caps: Caps) -> str:
    """Grouped, deduplicated tool briefing derived from the live registry — so the prompt
    can never advertise a tool that does not exist.

    Pass a role's :class:`ToolScope`, not the registry, and the briefing is scoped too: a role
    that is *shown* another role's tools will call them, and the only thing waiting on the other
    side of that call is a refusal and a wasted turn.
    """
    by_cat = tools.by_category()
    lines: list[str] = []
    order = ["observe", "docs", "roadmap", "fs", "godot", "unity", "blender", "git", "shell", "memory"]
    titles = {"observe": "Observation", "docs": "Project docs", "fs": "Files",
              "roadmap": "Feature ledger (one feature per session)",
              "godot": "Godot (primary engine lane)", "unity": "Unity (batchmode lane)",
              "blender": "Blender (asset generation)", "git": "Git", "shell": "Shell",
              "memory": "Host safety"}
    for cat in order + [c for c in sorted(by_cat) if c not in order]:
        specs = by_cat.get(cat)
        if not specs:
            continue
        gated = [s for s in specs if s.requires and not all(caps.have(c) for c in s.requires)]
        live = [s for s in specs if s not in gated]
        gated_ids = {id(s) for s in gated}
        live = [s for s in specs if id(s) not in gated_ids]
        head = titles.get(cat, cat.title())
        if live:
            lines.append(f"**{head}**")
            for s in live:
                extra = f" — {s.when_to_use}" if s.when_to_use else ""
                lines.append(f"- `{s.name}`: {s.description.rstrip('.')}{extra}")
        if gated:
            names = ", ".join(s.name for s in gated)
            missing = sorted({c for s in gated for c in s.requires if not caps.have(c)})
            lines.append(f"- (unavailable, needs {', '.join(missing)}: {names} — "
                         f"`gamebuilder init` installs them)")
    return "\n".join(lines)


def build_system_prompt(cfg, caps: Caps, tools: ToolRegistry | ToolScope,
                        detected: Any = None, engine: str = "godot") -> str:
    host = platform.node()
    ver = ""
    if caps.have("godot"):
        ver = caps.get("godot").version
    engine_bits = []
    if detected is not None and getattr(detected, "engines", None):
        for e in detected.engines:
            engine_bits.append(f"- {e.engine}: project at {e.project_root}"
                               f"{f' (binary {e.binary}, {e.version})' if e.binary else ' (binary MISSING)'}"
                               f"{f', main scene {e.entry}' if e.entry else ''}")
    else:
        new_project = (" Create one with `godot_cli_new_project`."
                       if _allows(tools, "godot_cli_new_project") else "")
        engine_bits.append("- no engine project detected yet." + new_project
                           + (" Do not invent engine work you cannot run: say what is missing."
                              if not _allows(tools, "godot_cli_new_project") else ""))

    # A scoped agent is a role, and the prompt has to say so where it matters: the tool list is
    # the model's map of what it may want, so an unscoped map is a map with holes punched in it
    # after the fact by a refusal.
    scoped = getattr(tools, "only", None) is not None
    owner = (getattr(tools, "owner", "") or "").strip()
    route = tools.handoff_route() if scoped else ""
    seat = f" as **{owner}**" if scoped and owner not in ("", "this") else ""
    tools_head = (
        f"Your tools{seat} — this list is complete and the harness enforces it, not "
        f"manners. Nothing outside it exists for you: do not try it, do not ask for it. If the "
        f"job needs something that is not here, {route} — reaching for another role's tool is a "
        f"refusal and a wasted turn, not a workaround."
        if scoped else
        "Your tools (the only capabilities you have — do not invent others):")

    parts = [
        "You are gamebuilder: a senior game developer working autonomously at a terminal, "
        "shipping a playable game in this workspace. You are not a general-purpose chat "
        "assistant and the work is not generic coding — it is game development: game feel, "
        "mechanics, scenes, shaders, meshes, animations, audio, frame budgets, playtests.",
        "",
        f"Environment: {host}, NVIDIA GB10 (DGX Spark), aarch64, 121 GiB unified memory, "
        f"Python {platform.python_version()}. Model: {cfg.llm.model} "
        f"({cfg.llm.context_tokens:,} token window, reasoning available via `reasoning`).",
        f"Engine lanes available: "
        f"Godot {'4 headless — VERIFIED WORKING here (' + ver + ')' if caps.have('godot') else 'not installed'}"
        f"{', Unity batchmode' if caps.have('unity') else ', Unity batchmode (not installed on this node)'}. "
        f"Blender: {'installed' if caps.have('blender') else 'not installed (asset lane gated)'}",
        "",
        "Project layout:",
        *engine_bits,
        "",
        "Operational documents (they are the contract; keep them current):",
        "- docs/GDD.md — design of record: mechanics, scope with counts, art direction with "
        "triangle budgets, milestones, acceptance tests.",
        "- docs/STATE.md — handover state, rewritten automatically at compaction.",
        "- docs/ERRORS.md — written when the circuit breaker halts the loop.",
        "- docs/ASSETS.md — provenance and licence for every generated/placeholder asset.",
        "",
        for_role(LOOP_RULES, tools),
        for_role(GODOT4_RULES, tools) if engine in ("godot", "auto") else "",
        for_role(UNITY_RULES, tools) if caps.have("unity") or engine == "unity" else "",
        "",
        tools_head,
        tool_catalogue(tools, caps),
        "",
        STYLE,
    ]
    return scrub("\n".join(p for p in parts if p is not None), tools)


def volatile_context(cfg, caps: Caps, wd, registry: ToolRegistry | ToolScope, session=None,
                     milestone: str = "") -> str:
    """Per-turn state note. Deliberately separate from the system prompt so the cached
    prefix stays byte-identical across turns."""
    s = wd.sample(force=True) if wd else None
    lines = [f"[context {time.strftime('%H:%M:%S')}]"]
    if s is not None:
        lines.append(f"host: MemAvailable {s.available_gib:.1f} GiB -> {s.level.label()}"
                     f"{'; heavy passes are being refused' if wd.paused else ''}")
    if session is not None:
        st = session.stats()
        lines.append(f"session {st['session']}: {st['active']} active turns, "
                     f"{st['milestones']} committed milestones, {st['compactions']} compactions")
    if milestone:
        lines.append(f"current milestone: {milestone}")
    if (_allows(registry, "git_milestone") or _allows(registry, "git_commit")
            or _only(registry) is None):
        lines.append("reminder: verify with an engine pass before you claim anything works, and "
                     "pass that verdict as `evidence` when you commit.")
    else:
        # Every role used to be told to "pass that verdict when you commit" while holding no commit
        # tool — and no role may commit at all; the factory does it, from QA's captured verdict.
        lines.append("reminder: verify with an engine pass before you claim anything works; the "
                     "loop, not you, commits — and only from the verdict your pass produced.")
    return "\n".join(lines)
