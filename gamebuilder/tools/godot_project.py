"""`godot_project` — read and safely edit a Godot project **without booting the engine**.

Why this exists is one measured fact: `$GODOT --headless --quit` (the gate the operator's
AGENTS.md documents) says absolutely nothing about a broken `.tscn`. Reproduced on this box
with Godot 4.7.2 arm64: a scene whose `[ext_resource]` points at a script that does not
exist and a texture that does not exist boots green, exit 0, no output — because nothing
loaded that scene. The engine only complains when something actually `load()`s it, which is
the same blind spot `gb_lint.gd` was written for on the script side.

So the project's structure is checked twice: here, in pure Python (free: no GPU seat, no
engine boot, no inference tokens, works with the engine absent), and in-engine by the lint
pass which additionally catches what only the engine knows (corrupt binaries, shader
compile failures, resource type lies).

The same module owns the *writes* an agent otherwise gets wrong by hand-editing text:
`project.godot` settings, autoloads and input bindings, all line-oriented so a human's
comments and ordering survive the edit. Everything returned to the model names file:line.

Pure functions and dataclasses only: no engine, no I/O side effects beyond the caller's own
file writes, and therefore fully testable offline.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: Directories that are never project source. `.godot` is the import cache, `addons` holds
#: third-party code the agent did not write and must not be scolded for.
SKIP_DIRS = frozenset({".godot", ".git", ".import", "addons", ".cache", "__pycache__",
                       ".vscode", "android", "ios", "docs", ".gamebuilder"})

#: generated per godot_cli_eval call; it is the tool's scratch file, not project source, and a
#: stale one must never show up as an orphan script or a lint failure
SKIP_FILES = frozenset({"gb_eval_gen.gd"})

SCENE_EXTS = (".tscn",)
RESOURCE_EXTS = (".tres",)
SCRIPT_EXTS = (".gd",)
ASSET_EXTS = (".png", ".jpg", ".jpeg", ".svg", ".webp", ".glb", ".gltf", ".fbx", ".obj",
              ".ogg", ".wav", ".mp3", ".ttf", ".otf", ".hdr", ".exr", ".ktx", ".ktx2")

RES_RE = re.compile(r"\bres://[^\s'\"(),;\]]*")
EXT_RE = re.compile(r"^\[ext_resource\b([^\]]*)\]", re.M)
SUB_RE = re.compile(r"^\[sub_resource\b([^\]]*)\]", re.M)
NODE_RE = re.compile(r"^\[node\b([^\]]*)\]", re.M)
CONN_RE = re.compile(r"^\[connection\b([^\]]*)\]", re.M)
HEADER_RE = re.compile(r"^\[(gd_scene|gd_resource)\b([^\]]*)\]", re.M)
ATTR_RE = re.compile(r'(?P<key>\w+)=(?:"(?P<str>[^"]*)"|(?P<val>[^\s\]]+))')
# A reference to a resource declared elsewhere in the same file: ExtResource("id") / SubResource("id").
# tscn.rst: the id must be declared by an [ext_resource]/[sub_resource] in this file, and a
# sub_resource may only reference subs declared *before* it. Both are import failures the boot
# pass cannot see (an unreferenced scene is never loaded by --quit).
RES_REF_RE = re.compile(r'\b(ExtResource|SubResource)\(\s*"?([^")\s]+)"?\s*\)')
CLASS_NAME_RE = re.compile(r"^\s*class_name\s+([A-Za-z_][\w.]*)", re.M)
EXTENDS_RE = re.compile(r"^\s*extends\s+\"?([A-Za-z_][\w.]*)\"?", re.M)
FUNC_RE = re.compile(r"^\s*(?:@\w+\s+)*func\s+([A-Za-z_]\w*)", re.M)
SIGNAL_RE = re.compile(r"^\s*signal\s+([A-Za-z_]\w*)", re.M)
PRELOAD_RE = re.compile(r"\b(?:load|preload|ResourceLoader\.exists)\s*\(\s*[\"'](res://[^\"']+)[\"']")
# A runtime *write* to res:// — data_paths.rst: "when the game is running, the project's file
# system will likely be read-only", so persistent data belongs in user://. This passes every
# engine pass (headless --path . has a writable project dir) and only fails in the exported game,
# where res:// is packed read-only — so the offline scan is the only oracle that can see it.
# Deliberately narrow: a literal res:// path *and* an explicit WRITE/WRITE_READ mode, so a read,
# a variable mode, or a constructed path is never accused.
RES_WRITE_RE = re.compile(
    r"FileAccess\.open\(\s*[\"'][^\"']*res://[^\"']*[\"']\s*,\s*FileAccess\.(WRITE_READ|WRITE)\b")
# import_process.rst: imported assets (images/audio/fonts/3D) are stored in .godot/imported/ and
# the *originals* are not exported, so FileAccess on one works in the editor and breaks in the
# export — ResourceLoader/load() is the door that resolves the imported copy. Deliberately
# conservative: only extensions Godot always imports, and only a literal res:// path. Native
# formats (.json/.txt/.cfg/.csv/.tres/…) are never matched, so reading those with FileAccess
# (the correct thing) is not accused.
IMPORTED_ASSET_EXT = ("png|jpg|jpeg|webp|bmp|tga|svg|exr|hdr|wav|ogg|mp3|"
                      "ttf|otf|woff2|woff|glb|gltf|fbx|obj")
RES_READ_RE = re.compile(
    r"FileAccess\.open\(\s*[\"'][^\"']*res://[^\"']*\.(?:" + IMPORTED_ASSET_EXT + r")[\"']"
    r"\s*(?:,\s*([A-Za-z_][\w.]*))?\s*\)")
_RES_WRITE_MODES = {"FileAccess.WRITE", "FileAccess.WRITE_READ", "WRITE", "WRITE_READ"}
_RES_READ_MODES = {"FileAccess.READ", "READ"}
TOOL_RE = re.compile(r"^\s*@tool\b", re.M)

#: `project.godot` values that must come from this set for the engine to boot at all.
#: What the editor calls each renderer inside `application/config/features` (Godot stores the
#: display name there, not the setting token — the two vocabularies are why this check exists).
RENDERER_FEATURE_NAMES = {"forward_plus": "Forward Plus", "mobile": "Mobile",
                          "gl_compatibility": "GL Compatibility"}

RENDERERS = ("forward_plus", "mobile", "gl_compatibility")


# --------------------------------------------------------------------------- #
# problems
# --------------------------------------------------------------------------- #
@dataclass
class Problem:
    """One structural defect, addressed as file:line with the fix in its own words."""

    file: str                       # project-relative ("scenes/main.tscn")
    code: str                       # stable id, e.g. "missing-ext-resource"
    message: str
    line: int = 0
    severity: str = "error"         # error | warning | info
    hint: str = ""

    def key(self) -> tuple[str, int, str, str]:
        return (self.file, self.line, self.code, self.message)

    def short(self) -> str:
        loc = self.file or "?"
        if self.line:
            loc += f":{self.line}"
        return f"{loc}: [{self.severity}] {self.code}: {self.message}"

    def as_dict(self) -> dict[str, Any]:
        return {"file": self.file, "line": self.line, "code": self.code,
                "severity": self.severity, "message": self.message, "hint": self.hint}


# --------------------------------------------------------------------------- #
# project.godot
# --------------------------------------------------------------------------- #
#: Suffixes Godot's importer turns into `.godot/imported/*` artefacts. The list exists so that
#: "this file has never been imported" is an *offline* fact: a missing `.import` sidecar next to
#: one of these means the engine has never seen the file, and a pass that loads it will report
#: `No loader found for resource` — a phantom error about a file that exists, in a project whose
#: author just added it.
IMPORTABLE_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".svg", ".tga", ".bmp", ".exr", ".hdr", ".gif",
    ".ogg", ".wav", ".mp3", ".flac", ".glb", ".gltf", ".obj", ".fbx",
    ".ttf", ".otf", ".woff", ".woff2", ".font", ".material", ".shadergraph"})


def importable_assets(root: Path, *, limit: int = 5000) -> list[Path]:
    """Files under `root` that Godot must import, and that have no `.import` sidecar yet.

    Read-only and offline (no engine, no seat): the same cheap check `GodotCLI._ensure_imported()`
    already does for `class_name`s, extended to assets — because a cache that predates a *new
    texture* fails exactly the way a cache that predates a new class does, with the error landing
    in a file that is not the problem.
    """
    out: list[Path] = []
    root = Path(root)
    for p in _iter_files(root, IMPORTABLE_SUFFIXES):     # skips .godot/.git/addons for us
        if len(out) >= limit:
            break
        if (p.parent / (p.name + ".import")).is_file():
            continue                                     # imported already; the sidecar says so
        out.append(p)
    return out


def _attrs(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in ATTR_RE.finditer(text or ""):
        out[m.group("key")] = m.group("str") if m.group("str") is not None else (m.group("val") or "")
    return out


def parse_settings(text: str) -> dict[str, str]:
    """Flatten `project.godot` into {"section/key": raw value} — and keep going on junk.

    The file is INI-like but not INI: values may span lines (input actions), `#` and `;` are
    both comments, and the same key can appear in two sections. A parser that gives up on a
    surprise is a parser that tells the agent the project is broken when it is not, so
    unknown shapes are preserved as raw text rather than dropped.
    """
    out: dict[str, str] = {}
    section = ""
    key: str | None = None
    buf: list[str] = []
    depth = 0

    def flush() -> None:
        nonlocal key, buf, depth
        if key is not None:
            out[key] = "\n".join(buf).strip()
        key, buf, depth = None, [], 0

    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            flush()
            section = line[1:-1].strip()
            continue
        if key is not None:                       # inside a multi-line value
            buf.append(raw)
            depth += raw.count("{") + raw.count("[") + raw.count("(")
            depth -= raw.count("}") + raw.count("]") + raw.count(")")
            if depth <= 0:
                flush()
            continue
        if "=" in line:
            k, _, v = line.partition("=")
            key = f"{section}/{k.strip()}" if section else k.strip()
            buf = [v]
            depth = v.count("{") + v.count("[") + v.count("(") - v.count("}") - v.count("]") - v.count(")")
            if depth <= 0:
                flush()
    flush()
    return out


def settings_from_file(path: Path) -> dict[str, str]:
    try:
        return parse_settings(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return {}


def get_setting(settings: dict[str, str], key: str, default: str = "") -> str:
    v = settings.get(key, "")
    if v.startswith('"') and v.endswith('"') and len(v) >= 2:
        return v[1:-1]
    return v


def set_setting_text(text: str, key: str, value: str, *, unset: bool = False) -> tuple[str, str]:
    """Edit one `section/key` in project.godot text, preserving comments and ordering.

    Returns (new_text, description). Deliberately line-oriented rather than a rewrite:
    Godot's own `ProjectSettings.save()` drops the human's comments and every setting the
    file did not need, so an agent using it silently loses project configuration.
    """
    if "/" not in key:
        raise ValueError(f"setting key must be 'section/name', got {key!r}")
    section, _, name = key.partition("/")
    lines = (text or "").splitlines()
    sec_header = f"[{section}]"
    # locate the section
    start = -1
    for i, ln in enumerate(lines):
        if ln.strip() == sec_header:
            start = i
            break
    rendered = f"{name}={value}"
    if start >= 0:
        end = len(lines)
        for j in range(start + 1, len(lines)):
            if lines[j].strip().startswith("[") and lines[j].strip().endswith("]"):
                end = j
                break
        for j in range(start + 1, end):
            stripped = lines[j].strip()
            if stripped.startswith(f"{name}=") or stripped.startswith(f"{name} ="):
                if unset:
                    return "\n".join(lines[:j] + lines[j + 1:]).rstrip() + "\n", f"removed {key}"
                if lines[j].strip() == rendered:
                    return "\n".join(lines) + ("\n" if not text.endswith("\n") else ""), f"{key} already set to {value}"
                lines[j] = rendered
                return "\n".join(lines) + ("\n" if not text.endswith("\n") else ""), f"set {key} = {value}"
        if unset:
            return "\n".join(lines) + ("\n" if not text.endswith("\n") else ""), f"{key} was not set"
        # insert at the end of the section body, keeping a blank line before the next one
        insert = end
        while insert > start + 1 and not lines[insert - 1].strip():
            insert -= 1
        lines.insert(insert, rendered)
        return "\n".join(lines) + "\n", f"added {key} = {value}"
    if unset:
        return "\n".join(lines) + ("\n" if not text.endswith("\n") else ""), f"{key} was not set"
    tail = ["", sec_header, "", rendered, ""]
    return "\n".join(lines).rstrip() + "\n" + "\n".join(tail) + "\n", f"created [{section}] with {key} = {value}"


def input_event_key_text(keycode: int, *, physical: bool = True, ctrl: bool = False,
                         shift: bool = False, alt: bool = False, meta: bool = False) -> str:
    """The canonical `Object(InputEventKey,…)` serialisation Godot itself writes.

    Written out longhand on purpose: Godot exposes no binding to serialise an InputEvent for
    project.godot (`InputMap.save_to_project_settings` is C++-only, `PropertyListHelper` is
    unbound), and the engine verifies the result — `godot_cli_project_setting` re-reads the
    action through `InputMap` in a real pass, so a wrong field name is a failure here rather
    than a silently unbindable action.
    """
    if keycode is None:
        # An unknown key name must not become an event with `"physical_keycode":None`: the action
        # then *looks* bound in the input map while nothing can ever press it. Refuse, and let the
        # caller say which name it got wrong.
        raise ValueError("unknown key name (no such Key constant) — use a name like up, down, "
                         "space, enter, r, or a numeric Key code")
    fields = [
        '"resource_local_to_scene":false', '"resource_name":""', '"device":-1', '"window_id":0',
        f'"alt_pressed":{"true" if alt else "false"}',
        f'"shift_pressed":{"true" if shift else "false"}',
        f'"ctrl_pressed":{"true" if ctrl else "false"}',
        f'"meta_pressed":{"true" if meta else "false"}',
        '"pressed":false',
        f'"keycode":{keycode if not physical else 0}',
        f'"physical_keycode":{keycode if physical else 0}',
        '"key_label":0', '"unicode":0', '"location":0', '"echo":false', '"script":null',
    ]
    return "Object(InputEventKey," + ",".join(fields) + ")"


def input_action_text(action_text: str | None, event_texts: list[str],
                      deadzone: float = 0.5) -> tuple[str, int]:
    """Body of one `[input]` action, in the shape Godot writes (and `InputMap` reads back).

    Returns (body, how many events were genuinely new) — binding the same key twice is a no-op
    the engine would silently accept, and a tool that reports success for work it did not do is
    the kind of claim this harness does not make.
    """
    existing: list[str] = []
    if action_text:
        # keep any events already bound: an agent adding 'D' to `move_right` must not lose 'Right'
        for m in re.finditer(r"Object\(InputEvent\w+,[^\n]*\)", action_text):
            existing.append(m.group(0))
    fresh = [e for e in event_texts if e not in existing]
    events = existing + fresh
    body = '"deadzone": %s' % (f"{deadzone:g}")
    inner = ",\n".join(events)
    return "{\n%s,\n\"events\": [%s]\n}" % (body, inner), len(fresh)


def bind_input_text(text: str, action: str, event_texts: list[str],
                    deadzone: float = 0.5) -> tuple[str, str]:
    """Add key bindings to an input action in project.godot text."""
    lines = (text or "").splitlines()
    start = -1
    for i, ln in enumerate(lines):
        if ln.strip() == "[input]":
            start = i
            break
    quoted = f'"{action}"=' if not action.startswith('"') else f"{action}="
    if start >= 0:
        # find the action's block: `"jump"={` .. `}`
        i = start + 1
        end = len(lines)
        for j in range(start + 1, len(lines)):
            if lines[j].strip().startswith("[") and lines[j].strip().endswith("]"):
                end = j
                break
        while i < end:
            stripped = lines[i].strip()
            if stripped.startswith(quoted) or stripped.startswith(f"{action}="):
                body_start = i
                depth = 0
                k = i
                while k < end:
                    depth += lines[k].count("{") + lines[k].count("[") + lines[k].count("(")
                    depth -= lines[k].count("}") + lines[k].count("]") + lines[k].count(")")
                    if depth <= 0 and k > i:
                        break
                    if depth <= 0 and "{" not in lines[k]:
                        break
                    k += 1
                block = "\n".join(lines[body_start:k + 1])
                value, added = input_action_text(block, event_texts, deadzone)
                new_block = [f"{quoted}{value}"]
                lines[body_start:k + 1] = new_block
                if added == 0:
                    return "\n".join(lines) + "\n", f"action {action!r} already had those bindings"
                return "\n".join(lines) + "\n", f"bound {added} event(s) on action {action!r}"
            i += 1
        # action not present: append it inside [input]
        insert = end
        while insert > start + 1 and not lines[insert - 1].strip():
            insert -= 1
        block, _added = input_action_text(None, event_texts, deadzone)
        # The `boost=` prefix, not just the block. Writing a bare `{…}` here (the first draft) produced
        # a file Godot parses as nothing at all: the tool said "created input action 'boost'", the
        # scanner still listed no such action, and every `is_action_just_pressed("boost")` in the game
        # was dead while the log claimed the binding was made. The other two branches already prefixed;
        # this is the branch an agent hits for a *new* action, which is the common case.
        lines[insert:insert] = [f"{quoted}{block}", ""]
        return "\n".join(lines) + "\n", f"created input action {action!r} with {len(event_texts)} event(s)"
    tail = ["", "[input]", "",
            f"{quoted}{input_action_text(None, event_texts, deadzone)[0]}", ""]
    return "\n".join(lines).rstrip() + "\n" + "\n".join(tail) + "\n", \
        f"created [input] with action {action!r}"


def autoload_name_ok(name: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z_][\w]*", name or ""))


#: The Godot `Key` enum values this lane may bind, **measured from the engine** — every special-key
#: constant below was read out of Godot 4.7.2's own `Key` enum on this box, and
#: `tests/test_godot_lane.py::KeyConstantParityTests` boots the binary and pins every name against
#: it on every run that has one. The values are not remembered on purpose: the first version of this
#: table was hand-typed and wrong on nearly every entry — `up` was 4194306, which is **TAB** — so
#: every scaffolded project bound its arrow keys to Tab/Backtab/Backspace/Enter. The game on
#: `snake_13122026_A` shipped that way for 16 hours: functional, booting, 45 green tests — and the
#: operator could not steer the snake with the arrow keys, because pressing Up pressed Tab. (WASD
#: worked, which is why the unit tests passed: the ASCII codes were right, and the directional-input
#: test resolved its events from the *bound* map, so it exercised Tab and called it a pass.)
#: Godot 4's enum has no left/right variants for the modifiers; both spellings resolve to the one
#: constant the engine actually has.
KEY_CONSTANTS: dict[str, int] = {
    "escape": 4194305, "tab": 4194306, "backtab": 4194307, "backspace": 4194308,
    "enter": 4194309, "kp_enter": 4194310, "insert": 4194311, "delete": 4194312,
    "pause": 4194313, "print": 4194314, "sysreq": 4194315, "clear": 4194316,
    "home": 4194317, "end": 4194318, "left": 4194319, "up": 4194320,
    "right": 4194321, "down": 4194322, "pageup": 4194323, "pagedown": 4194324,
    "shift": 4194325, "ctrl": 4194326, "meta": 4194327, "alt": 4194328,
    "capslock": 4194329, "numlock": 4194330,
    "f1": 4194332, "f2": 4194333, "f3": 4194334, "f4": 4194335, "f5": 4194336,
    "f6": 4194337, "f7": 4194338, "f8": 4194339, "f9": 4194340, "f10": 4194341,
    "f11": 4194342, "f12": 4194343, "f13": 4194344,
    "lshift": 4194325, "rshift": 4194325, "lctrl": 4194326, "rctrl": 4194326,
    "lalt": 4194328, "ralt": 4194328, "lmeta": 4194327, "rmeta": 4194327,
    "lsuper": 4194327, "rsuper": 4194327,
    "space": 32, "comma": 44, "period": 46, "minus": 45, "plus": 43, "slash": 47,
    "backslash": 92, "semicolon": 59, "quoteleft": 96,
}


def key_constant(name: str) -> int | None:
    """Map a friendly key name to the Godot `Key` enum value (see :data:`KEY_CONSTANTS`)."""
    s = (name or "").strip().lower()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s in KEY_CONSTANTS:
        return KEY_CONSTANTS[s]
    if s.startswith("key") and s[1:] in KEY_CONSTANTS:
        return KEY_CONSTANTS[s[1:]]
    if len(s) == 1:
        return ord(s.upper()) if s.isalpha() else ord(s)
    if len(s) == 2 and s[0] == "k" and s[1].isalpha():
        return ord(s[1].upper())
    # The names people actually type are in the table above (`up`/`down`/`left`/`right` and their
    # `key*` spellings), but the history matters: `input_event_key_text(None)` used to write
    # `"physical_keycode":None` into project.godot, an event nothing can ever press while the input
    # map reports the action as bound. That is the exact defect the scanner now catches.
    if s.startswith("key_"):
        return key_constant(s[4:])
    if s.startswith("key") and len(s) > 3 and s[3].isalpha():
        return key_constant(s[3:])
    return None


# --------------------------------------------------------------------------- #
# scenes
# --------------------------------------------------------------------------- #
@dataclass
class ExtResource:
    id: str
    type: str
    path: str
    line: int
    uid: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "type": self.type, "path": self.path, "line": self.line}


@dataclass
class SceneNode:
    name: str
    type: str
    parent: str                     # "." for root, else a node name path
    line: int
    path: str = ""                  # resolved: "Main" / "Main/UI/Score"
    props: dict[str, str] = field(default_factory=dict)
    script: str = ""                # res:// of the attached script, "" if none
    script_id: str = ""             # the ext_resource id it came from
    root_child: bool = False        # written as parent="." — a direct child of the scene root
    # Whether the node header actually carried a `parent=` attribute. TSCN identifies the scene
    # root by the *absence* of `parent=`, so this is what tells a real root from a child written
    # as parent="." — and what lets the scan catch a second root or a root that carries a parent,
    # both of which make Godot fail to import the file (tscn.rst: "exactly one scene root").
    has_parent_attr: bool = True
    # The ext_resource id this node instances (instance=ExtResource("id")), "" if not instanced.
    instance_id: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "name": self.name, "type": self.type,
                "script": self.script, "line": self.line, "props": self.props}


@dataclass
class Connection:
    signal: str
    from_node: str
    to_node: str
    method: str
    line: int

    def as_dict(self) -> dict[str, Any]:
        return {"signal": self.signal, "from": self.from_node, "to": self.to_node,
                "method": self.method, "line": self.line}


@dataclass
class Scene:
    """One `.tscn`/`.tres` read as data."""

    rel: str                        # project-relative, e.g. "scenes/main.tscn"
    res: str                        # "res://scenes/main.tscn"
    kind: str = "scene"             # scene | resource
    load_steps: int = 0
    format_version: int = 3
    ext: list[ExtResource] = field(default_factory=list)
    subs: list[ExtResource] = field(default_factory=list)
    nodes: list[SceneNode] = field(default_factory=list)
    connections: list[Connection] = field(default_factory=list)
    malformed: list[str] = field(default_factory=list)
    # (id, line, body_text) per [sub_resource], in file order. The body is what lets the scan
    # check two import failures the boot pass cannot see: a SubResource("x") reference to an id
    # this file never declares, and a reference to a sub_resource declared *later* in the file
    # (tscn.rst: "the referring resource must appear before the reference to it").
    sub_bodies: list[tuple[str, int, str]] = field(default_factory=list)

    by_path: dict[str, SceneNode] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.rel, "res": self.res, "nodes": [n.as_dict() for n in self.nodes],
                "ext": [e.as_dict() for e in self.ext],
                "connections": [c.as_dict() for c in self.connections]}

    @property
    def root_name(self) -> str:
        return self.nodes[0].name if self.nodes else ""

    def node_at(self, addr: str) -> "SceneNode | None":
        """Resolve a node address in *either* dialect.

        A `[connection]`'s `from=`/`to=` is written root-**relative** (`"Go"`, `"HUD/Score"`, `"."`
        for the root), while `nodes[].path` and everything the agent sees from
        `godot_cli_scene(op=list)` is root-**inclusive** (`"Main/HUD/Score"`). Comparing one against
        the other used to report a perfectly good connection as pointing at a node that "is not in
        this scene" — an error that blocks a commit and sends the agent to "fix" a line that was
        never wrong.
        """
        a = (addr or "").strip()
        if not a or a in (".", ".."):
            return self.nodes[0] if self.nodes else None
        root = self.root_name
        for cand in (a, f"{root}/{a}" if root else a):
            n = self.by_path.get(cand)
            if n is not None:
                return n
        return None

    def tree_lines(self, limit: int = 80) -> list[str]:
        """An indented node tree — what `fs_read` of a .tscn should have been."""
        lines: list[str] = []
        for n in self.nodes[:limit]:
            depth = n.path.count("/")
            mark = f"  ({n.script})" if n.script else ""
            lines.append(f"{'  ' * depth}{n.path}  «{n.type}»{mark}")
        if len(self.nodes) > limit:
            lines.append(f"  … {len(self.nodes) - limit} more nodes")
        for c in self.connections[:20]:
            lines.append(f"  signal {c.from_node}.{c.signal} -> {c.to_node}.{c.method}")
        return lines


def parse_scene(path: Path, rel: str, res: str) -> Scene:
    text = path.read_text(encoding="utf-8", errors="replace")
    kind = "scene" if rel.endswith(".tscn") else "resource"
    sc = Scene(rel=rel, res=res, kind=kind)
    hdr = HEADER_RE.search(text)
    if hdr is None:
        sc.malformed.append("no [gd_scene]/[gd_resource] header — this file is not a scene")
    else:
        a = _attrs(hdr.group(2) or "")
        if hdr.group(1) == "gd_scene":
            sc.kind = "scene"
        elif a.get("type", "").lower().endswith("scene"):
            sc.kind = "scene"
        else:
            sc.kind = "resource"
        if a.get("load_steps"):
            sc.load_steps = int(a["load_steps"] or 0)
        if a.get("format"):
            try:
                sc.format_version = int(a["format"])
            except ValueError:
                pass
    offset = text[:hdr.start()].count("\n") + 1 if hdr else 1

    for m in EXT_RE.finditer(text):
        a = _attrs(m.group(1))
        sc.ext.append(ExtResource(id=a.get("id", ""), type=a.get("type", ""),
                                  path=a.get("path", ""),
                                  line=text[:m.start()].count("\n") + 1, uid=a.get("uid", "")))
    # Every section header's start offset, so a [sub_resource]'s body can be cut at the next
    # header of *any* kind (a sub may be followed by another sub, a node or a connection).
    _hdr_starts = sorted(m.start() for m in
                         list(EXT_RE.finditer(text)) + list(SUB_RE.finditer(text)) +
                         list(NODE_RE.finditer(text)) + list(CONN_RE.finditer(text)))
    for m in SUB_RE.finditer(text):
        a = _attrs(m.group(1))
        # inline resources: they live in the file itself, so they have no path to check —
        # but they do count towards load_steps, which is where a truncated edit shows up
        sc.subs.append(ExtResource(id=a.get("id", ""), type=a.get("type", ""),
                                  path="", line=text[:m.start()].count("\n") + 1))
        nxt = next((p for p in _hdr_starts if p > m.start()), len(text))
        sc.sub_bodies.append((a.get("id", ""), text[:m.start()].count("\n") + 1,
                              text[m.end():nxt]))

    # node blocks: the header line plus the `key = value` lines that follow it
    node_matches = list(NODE_RE.finditer(text))
    conn_matches = list(CONN_RE.finditer(text))
    for i, m in enumerate(node_matches):
        a = _attrs(m.group(1))
        name = a.get("name", "")
        parent = a.get("parent", "")
        line = text[:m.start()].count("\n") + 1
        end = node_matches[i + 1].start() if i + 1 < len(node_matches) else len(text)
        for cm in conn_matches:
            if cm.start() < end:
                end = min(end, cm.start())
        props: dict[str, str] = {}
        for ln in text[m.end():end].splitlines():
            s = ln.strip()
            # TSCN single-line comments start with `;` (tscn.rst) — a `; note = value` line is a
            # comment, not a property. `#` is not a TSCN comment, but skipping it too is harmless.
            if not s or s.startswith("#") or s.startswith(";") or s.startswith("["):
                continue
            if "=" in s:
                k, _, v = s.partition("=")
                props[k.strip()] = v.strip()
        # `.tscn` addresses are root-*relative* (`parent="."` on a root child), which reads as two
        # root-level nodes in a tree view and made the indent lie about who is whose child. Store
        # root-inclusive paths — the same shape `godot_cli_scene(op=list)` prints from inside the
        # engine — so one address works in both places.
        path = name if parent == "" or parent == "." else f"{_norm_parent(parent)}/{name}"
        node = SceneNode(name=name, type=a.get("type", ""), parent=_norm_parent(parent),
                         line=line, path=path, props=props,
                         root_child=(parent == "" or parent == "."),
                         has_parent_attr=("parent" in a))
        _im = RES_REF_RE.search(a.get("instance", ""))
        if _im and _im.group(1) == "ExtResource":
            node.instance_id = _im.group(2)
        script_ref = props.get("script", "")
        mid = re.match(r'ExtResource\(?"([^"]+)"?\)?', script_ref)
        if mid:
            node.script_id = mid.group(1)
        elif script_ref.startswith('"res://') or script_ref.startswith("res://"):
            node.script = script_ref.strip('"')
        if name:
            sc.by_path[path] = node
        sc.nodes.append(node)

    root_name = sc.nodes[0].name if sc.nodes else ""
    if root_name:
        for i, n in enumerate(sc.nodes):
            if i == 0:
                n.path = n.name
            elif n.root_child:
                n.path = f"{root_name}/{n.name}"
            else:
                n.path = f"{root_name}/{n.parent}/{n.name}"
        sc.by_path = {n.path: n for n in sc.nodes if n.path}
    for m in conn_matches:
        a = _attrs(m.group(1))
        sc.connections.append(Connection(signal=a.get("signal", ""),
                                          from_node=_norm_parent(a.get("from", "")),
                                          to_node=_norm_parent(a.get("to", ".")),
                                          method=a.get("method", ""),
                                          line=text[:m.start()].count("\n") + 1))
    for e in sc.ext:
        if e.id and any(n.script_id == e.id for n in sc.nodes):
            for n in sc.nodes:
                if n.script_id == e.id:
                    n.script = e.path
    return sc


def _norm_parent(p: str) -> str:
    p = (p or ".").strip().strip('"')
    return "." if p in ("", ".") else p


# --------------------------------------------------------------------------- #
# scripts
# --------------------------------------------------------------------------- #
@dataclass
class ScriptInfo:
    rel: str
    res: str
    extends: str = ""
    class_name: str = ""
    tool: bool = False
    signals: list[str] = field(default_factory=list)
    funcs: list[str] = field(default_factory=list)
    refs: list[str] = field(default_factory=list)      # res:// paths it loads/preloads
    res_writes: list[int] = field(default_factory=list)  # line numbers of res:// WRITE opens
    res_reads: list[int] = field(default_factory=list)   # line numbers of res:// imported-asset READs
    lines: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.rel, "extends": self.extends, "class_name": self.class_name,
                "signals": self.signals, "funcs": self.funcs, "refs": self.refs,
                "lines": self.lines}


def _res_read_lines(text: str) -> list[int]:
    """Line numbers of FileAccess.open calls that READ an imported asset from res://.

    The mode decides: an absent mode defaults to READ, and an explicit FileAccess.READ is a read;
    a WRITE/WRITE_READ mode is the *write* bug (RES_WRITE_RE already flags it, so it is skipped
    here rather than double-reported); anything else (a variable) is unknown and never accused."""
    out: list[int] = []
    for m in RES_READ_RE.finditer(text):
        mode = (m.group(1) or "").strip()
        if mode in _RES_WRITE_MODES:
            continue
        if mode == "" or mode in _RES_READ_MODES:
            out.append(text[:m.start()].count("\n") + 1)
    return out


def scan_script(path: Path, rel: str, res: str) -> ScriptInfo:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ScriptInfo(rel=rel, res=res)
    return ScriptInfo(rel=rel, res=res,
                      extends=(EXTENDS_RE.search(text).group(1) if EXTENDS_RE.search(text) else ""),
                      class_name=(CLASS_NAME_RE.search(text).group(1) if CLASS_NAME_RE.search(text) else ""),
                      tool=bool(TOOL_RE.search(text)),
                      signals=SIGNAL_RE.findall(text),
                      funcs=FUNC_RE.findall(text),
                      refs=sorted(set(PRELOAD_RE.findall(text))),
                      res_writes=[text[:m.start()].count("\n") + 1
                                  for m in RES_WRITE_RE.finditer(text)],
                      res_reads=_res_read_lines(text),
                      lines=text.count("\n") + 1)


# --------------------------------------------------------------------------- #
# the scan
# --------------------------------------------------------------------------- #
@dataclass
class ProjectScan:
    """Everything worth knowing about a Godot project, computed without the engine."""

    root: Path
    ok: bool = True
    has_project: bool = False
    project_file: str = ""
    engine_version: str = ""
    settings: dict[str, str] = field(default_factory=dict)
    main_scene: str = ""
    autoloads: dict[str, str] = field(default_factory=dict)
    input_actions: dict[str, list[str]] = field(default_factory=dict)
    scenes: dict[str, Scene] = field(default_factory=dict)
    scripts: dict[str, ScriptInfo] = field(default_factory=dict)
    assets: list[str] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)
    unreachable: list[str] = field(default_factory=list)
    orphans: list[str] = field(default_factory=list)
    imported: bool = False
    stale_import: bool = False
    counts: dict[str, int] = field(default_factory=dict)

    # -- convenience -------------------------------------------------------
    def errors(self) -> list[Problem]:
        return [p for p in self.problems if p.severity == "error"]

    def warnings(self) -> list[Problem]:
        return [p for p in self.problems if p.severity == "warning"]

    def add(self, file: str, code: str, message: str, *, line: int = 0,
            severity: str = "error", hint: str = "") -> None:
        p = Problem(file=file, code=code, message=message, line=line,
                    severity=severity, hint=hint)
        if p.key() not in {q.key() for q in self.problems}:
            self.problems.append(p)

    def scene_for(self, target: str) -> Scene | None:
        t = (target or "").strip().strip('"').replace("\\", "/")
        if not t:
            return None
        if t in self.scenes:
            return self.scenes[t]
        res = "res://" + t.lstrip("/") if not t.startswith("res://") else t
        if res in self.scenes:
            return self.scenes[res]
        for rel, sc in self.scenes.items():
            if rel == t or rel.endswith("/" + t) or sc.res == t:
                return sc
        return None

    def brief(self, max_problems: int = 20) -> str:
        lines = [f"GODOT PROJECT: {self.root}"]
        lines.append(f"  project.godot: {'yes' if self.has_project else 'MISSING'}"
                     f"{f' ({self.engine_version})' if self.engine_version else ''}"
                     f"  main scene: {self.main_scene or '(none)'}")
        lines.append("  " + " · ".join(f"{k}={v}" for k, v in sorted(self.counts.items())))
        if self.autoloads:
            lines.append("  autoloads: " + ", ".join(f"{k}={v}" for k, v in self.autoloads.items()))
        if self.input_actions:
            lines.append("  input actions: " + ", ".join(
                f"{k}[{len(v)}]" for k, v in sorted(self.input_actions.items())))
        if not self.imported:
            lines.append("  import cache: ABSENT — run godot_cli_import before trusting class_name")
        elif self.stale_import:
            lines.append("  import cache: OLDER than the newest script — run godot_cli_import")
        errs = self.errors()
        warns = self.warnings()
        if errs:
            lines.append(f"  {len(errs)} blocking problem(s):")
            for p in errs[:max_problems]:
                lines.append(f"    {p.short()}")
                if p.hint:
                    lines.append(f"      fix: {p.hint}")
            if len(errs) > max_problems:
                lines.append(f"    … {len(errs) - max_problems} more")
        if warns:
            lines.append(f"  {len(warns)} warning(s):")
            for p in warns[:8]:
                lines.append(f"    {p.short()}")
        if self.unreachable:
            lines.append("  never loaded by any scene/code (info): " + ", ".join(self.unreachable[:8])
                         + (f"  [+{len(self.unreachable) - 8} more unreachable file(s)]"
                            if len(self.unreachable) > 8 else ""))
        if self.orphans:
            lines.append("  scripts nothing references (info): " + ", ".join(self.orphans[:8])
                         + (f"  [+{len(self.orphans) - 8} more orphan(s)]"
                            if len(self.orphans) > 8 else ""))
        if not errs and not warns:
            lines.append("  no structural problems found")
        return "\n".join(lines)


def _iter_files(root: Path, exts: Iterable[str]) -> list[Path]:
    out: list[Path] = []
    exts = tuple(exts)
    for dirp, dirnames, filenames in _safe_walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in SKIP_DIRS and not d.startswith(".") and d != "node_modules"]
        for f in filenames:
            if f in SKIP_FILES:
                continue
            if f.lower().endswith(exts):
                out.append(Path(dirp) / f)
    return sorted(out)


def _safe_walk(root: Path):
    try:
        for tup in os.walk(root):
            yield tup
    except OSError:
        return


def _res(root: Path, p: Path) -> str:
    try:
        return "res://" + p.relative_to(root).as_posix()
    except ValueError:
        return p.as_posix()


def _rel(root: Path, p: Path) -> str:
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return str(p)


def res_to_path(root: Path, res: str) -> Path:
    """`res://a/b.gd` → <project>/a/b.gd (user:// is the writable dir, not project material)."""
    r = (res or "").strip().strip('"')
    if r.startswith("user://"):
        return root / ".user" / r[len("user://"):]
    if r.startswith("res://"):
        return root / r[len("res://"):]
    return root / r


def scan_project(project: Path) -> ProjectScan:
    """Read the whole project structure. Never runs the engine; never raises."""
    project = Path(project)
    scan = ProjectScan(root=project)
    pf = project / "project.godot"
    scan.project_file = _rel(project, pf)
    if not pf.is_file():
        scan.ok = False
        scan.has_project = False
        scan.add("project.godot", "no-project",
                 f"no project.godot under {project}",
                 hint="create one with godot_cli_new_project, or point GB_GODOT_PROJECT at the "
                      "directory that has project.godot")
        return scan
    scan.has_project = True
    text = pf.read_text(encoding="utf-8", errors="replace")
    scan.settings = parse_settings(text)
    scan.engine_version = get_setting(scan.settings, "application/config/features")
    scan.main_scene = get_setting(scan.settings, "application/run/main_scene")

    # --- autoloads
    for k, v in scan.settings.items():
        if k.startswith("autoload/"):
            name = k.split("/", 1)[1]
            target = v.strip().strip('"')
            star = target.startswith("*")
            if star:
                target = target[1:]
            scan.autoloads[name] = target
            if not target.startswith(("res://", "user://")):
                scan.add("project.godot", "autoload-not-a-script",
                         f"autoload {name} = {v} is not a res:// script",
                         hint="an autoload is a script path, e.g. autoload/Events=\"*res://autoload/events.gd\"")
            elif not res_to_path(project, target).is_file():
                scan.add("project.godot", "autoload-missing",
                         f"autoload {name} points at {target}, which does not exist",
                         hint="create the script, or remove the autoload line from project.godot")
            elif not star:
                scan.add("project.godot", "autoload-not-enabled",
                         f"autoload {name} = {target} is declared but disabled (no leading *)",
                         severity="warning",
                         hint='autoload/Name="*res://path/name.gd" — the * is what enables it')

    if scan.main_scene:
        if not res_to_path(project, scan.main_scene).is_file():
            scan.add("project.godot", "missing-main-scene",
                     f"application/run/main_scene = {scan.main_scene} does not exist",
                     hint="the game boots to nothing: create the scene or fix the path in "
                          "project.godot (godot_cli_project_setting can set it)")
    else:
        scan.add("project.godot", "no-main-scene",
                 "application/run/main_scene is empty — nothing runs, and `--quit` reports success",
                 severity="warning",
                 hint="godot_cli_project_setting(key=\"application/run/main_scene\", "
                      "value=\"res://scenes/main.tscn\")")
    icon = get_setting(scan.settings, "application/config/icon")
    if icon and not res_to_path(project, icon).is_file():
        scan.add("project.godot", "missing-icon", f"application/config/icon = {icon} is missing",
                 severity="warning", hint="delete the line or add the file; the engine warns on boot")
    renderer = get_setting(scan.settings, "rendering/renderer/rendering_method")
    if renderer and renderer not in RENDERERS:
        scan.add("project.godot", "bad-rendering-method",
                 f"rendering/renderer/rendering_method = {renderer!r} is not a known renderer",
                 hint=f"use one of {', '.join(RENDERERS)}")
    # The project may not hold two answers to "which renderer". `application/config/features` is the
    # editor's record of the last renderer chosen (`"Forward Plus"`, `"Mobile"`, `"GL Compatibility"`)
    # and the export lane reads it; `rendering_method` is what the runtime obeys. On
    # `snake_03122026` the two disagreed — `forward_plus` beside `"GL Compatibility"` — because a
    # session set one half and never the other, and the mismatch is exactly the kind of thing an
    # export lane trips over while every in-engine pass reports green. Absence on either side is
    # unknown, not a contradiction, and is said by neither line.
    features = get_setting(scan.settings, "application/config/features") or ""
    if renderer in RENDERERS and features:
        named = {v.lower() for k, v in RENDERER_FEATURE_NAMES.items() if k != renderer}
        # Whatever the settings line looked like (`PackedStringArray("4.7", "GL Compatibility")`),
        # the entries are the quoted strings inside it. Splitting on commas and stripping quotes
        # leaves a trailing `)` on the last entry, which matched nothing — the confident "no
        # mismatch" of a parser that could not read its own subject.
        said = {m.lower() for m in re.findall(r'"([^"]+)"', features)}
        clash = sorted(named & said)
        if clash:
            scan.add("project.godot", "renderer-features-mismatch",
                     f"rendering_method = {renderer!r} but application/config/features advertises "
                     f"{clash[0]!r} — the project names two renderers",
                     severity="warning",
                     hint="set both halves with godot_cli_project_setting: the method and "
                          f"application/config/features should name {RENDERER_FEATURE_NAMES[renderer]!r}")

    # --- input map
    for k, v in scan.settings.items():
        if k.startswith("input/"):
            action = k.split("/", 1)[1].strip('"')
            scan.input_actions[action] = re.findall(r"Object\(InputEvent(\w+),", v)
            if "deadzone" not in v:
                scan.add("project.godot", "input-action-shape",
                         f"input action {action!r} has no \"deadzone\" entry",
                         severity="warning",
                         hint='an action body is {"deadzone": 0.5, "events": […]}')

    # A *count* of declared actions is not an answer. An action with an empty `events` list parses,
    # is in the InputMap, and can never be pressed: `is_action_just_pressed` is false forever, so the
    # controller reading it is dead code that every tool swears is fine. `Workspace/snake_03122026`
    # had eight of them, every one empty, and the audit line read `input actions: 8`; the design, the
    # architecture and the acceptance criteria all asked for a ninth (`restart`) nobody had declared.
    # The invariant and causal harnesses press the project's own mapped actions, so with nothing
    # mapped they press nothing and the box measures nothing while reporting a run.
    unbound = [a for a, events in scan.input_actions.items() if not events]
    if unbound:
        shown = ", ".join(f"`{a}`" for a in sorted(unbound)[:8])
        more = f", +{len(unbound) - 8} more" if len(unbound) > 8 else ""
        # An accusation needs a subject. A scaffold with no scripts yet has nobody claiming a
        # control scheme, so every-unbound is a to-do; once the project has scripts, an input map
        # that cannot be pressed is a game that does not answer to the player — and the invariant
        # and causal harnesses press exactly those actions.
        # `scan.scripts` is not populated yet at this point in the pass, so ask the filesystem —
        # and asking is cheap: one directory walk of a project the scan is already reading.
        has_code = bool(_iter_files(project, SCRIPT_EXTS))
        every = len(unbound) == len(scan.input_actions) and has_code
        scan.add("project.godot", "input-actions-unbound",
                 f"{len(unbound)} of {len(scan.input_actions)} input action(s) have no key or "
                 f"controller binding ({shown}{more})"
                 + (" — nothing in the game can ever be pressed" if every else ""),
                 severity="error" if every else "warning",
                 hint='bind them with godot_cli_input_map(action="…", keys=["up", "w"]) — '
                      'an action body is {"deadzone": 0.5, "events": [Object(InputEventKey,…])}')


    # --- scenes / resources
    for f in _iter_files(project, SCENE_EXTS + RESOURCE_EXTS):
        rel, res = _rel(project, f), _res(project, f)
        try:
            sc = parse_scene(f, rel, res)
        except Exception as exc:                                   # noqa: BLE001 - a scan may not explode
            scan.add(rel, "unreadable", f"could not parse: {type(exc).__name__}: {exc}",
                     severity="warning", hint="open the file and check for stray bytes")
            continue
        scan.scenes[res] = sc
        for msg in sc.malformed:
            scan.add(rel, "malformed-scene", msg, line=1,
                     hint="the first line must be [gd_scene format=3 …] (load_steps= is optional "
                          "and deprecated since 4.6)")
        # format=3 is the only Godot 4.x serialisation (tscn.rst). A format=2 file is Godot 3 and
        # this scanner's regexes read it wrong, so say so rather than report phantom defects.
        if sc.format_version != 3:
            scan.add(rel, "bad-format",
                     f"file declares format={sc.format_version}, but Godot 4.x scenes/resources "
                     f"are format=3 (format=2 is Godot 3)", line=1, severity="warning",
                     hint="re-save from the Godot 4 editor, or convert the project; the offline "
                          "scan cannot be trusted on a foreign format")
        ids = {e.id: e for e in sc.ext if e.id}
        all_ids = {**{e.id: e for e in sc.subs if e.id}, **ids}
        sub_line = {e.id: e.line for e in sc.subs if e.id}
        # --- sub_resource bodies (scenes *and* resources): an id this file never declares, or a
        # SubResource("x") pointing at a sub declared *later*, are both import failures.
        for sid, sline, body in sc.sub_bodies:
            for kind, rid in RES_REF_RE.findall(body):
                if kind == "SubResource":
                    if rid not in sub_line:
                        scan.add(rel, "unknown-resource-ref",
                                 f"sub_resource {sid!r} references SubResource({rid!r}), which "
                                 f"this file never declares", line=sline,
                                 hint="add the [sub_resource type=… id=\"" + rid + "\"] block, "
                                      "or drop the reference — the scene fails to import without it")
                    elif sub_line[rid] > sline:
                        scan.add(rel, "sub-resource-order",
                                 f"sub_resource {sid!r} (line {sline}) references SubResource({rid!r}) "
                                 f"declared later at line {sub_line[rid]}", line=sline,
                                 hint="tscn.rst: a resource that references another must appear "
                                      "*after* it — move the referenced [sub_resource] block above "
                                      "this one, or the file fails to import")
                elif rid not in ids:
                    scan.add(rel, "unknown-resource-ref",
                             f"sub_resource {sid!r} references ExtResource({rid!r}), which this "
                             f"file never declares", line=sline,
                             hint="add the matching [ext_resource …] block, or drop the reference")
        if sc.kind != "scene":
            continue
        declared = sc.load_steps
        actual = 1 + len(sc.ext) + len(sc.subs)
        if declared and declared != actual:
            scan.add(rel, "load-steps-mismatch",
                     f"load_steps={declared} but the file declares {actual - 1} resource(s)",
                     line=1, severity="warning",
                     hint="harmless to the engine (and deprecated since 4.6), but a hand edit was "
                          "almost certainly truncated — a correct value is 1 + ext_resources + "
                          "sub_resources, or omit load_steps entirely")
        seen_ids: set[str] = set()
        for e in sc.ext:
            if e.id in seen_ids:
                scan.add(rel, "duplicate-ext-id", f"ext_resource id {e.id!r} declared twice",
                         line=e.line, hint="each ext_resource needs a unique id")
            seen_ids.add(e.id)
            if not e.path:
                scan.add(rel, "ext-resource-no-path", f"ext_resource {e.id!r} has no path",
                         line=e.line, hint="each [ext_resource] needs path=\"res://…\"")
            elif not res_to_path(project, e.path).is_file():
                scan.add(rel, "missing-ext-resource",
                         f"[ext_resource] {e.id!r} ({e.type}) points at {e.path}, which does not exist",
                         line=e.line,
                         hint="the scene fails the moment anything loads it — and `--quit` never "
                              "loads an unreferenced scene, so this is invisible to the boot pass. "
                              "Create/restore the file or drop the reference")
        # --- scene root structure (tscn.rst): exactly one root, it is the first node, and it
        # carries NO `parent=` attribute. A second root or a root with a parent makes Godot fail
        # to import the file — and --quit never loads an unreferenced scene, so it stays invisible.
        if sc.nodes:
            if sc.nodes[0].has_parent_attr:
                scan.add(rel, "bad-scene-root",
                         f"the scene root {sc.nodes[0].name!r} carries a parent= attribute, but "
                         f"the root must have none", line=sc.nodes[0].line,
                         hint='the first [node] block is the scene root and must be written as '
                              '[node name="…" type="…"] with no parent= — Godot refuses to import '
                              'a scene whose root has a parent')
            for n in sc.nodes[1:]:
                if not n.has_parent_attr:
                    scan.add(rel, "second-root",
                             f"node {n.name!r} has no parent= attribute, so the scene has a second "
                             f"root (after {sc.nodes[0].name!r})", line=n.line,
                             hint='every node after the first needs parent="." (a direct child of '
                                  'the root) or parent="<path>" — Godot fails to import a scene '
                                  'with more than one root')
        parents = {"."}
        for n in sc.nodes:
            if not n.name:
                scan.add(rel, "unnamed-node", "a [node] block has no name", line=n.line,
                         hint='[node name="Score" type="Label" parent="."]')
                continue
            if "/" in n.name:
                scan.add(rel, "bad-node-name",
                         f"node name {n.name!r} contains '/' (node names may not contain paths)",
                         line=n.line,
                         hint="create the intermediate parent nodes instead, or use godot_cli_scene")
            if n.parent not in parents:
                scan.add(rel, "bad-node-parent",
                         f"node {n.name!r} has parent={n.parent!r}, which is not defined earlier "
                         f"in the scene", line=n.line,
                         hint="a node's parent must be a node defined above it; '.' means the root. "
                              "Prefer godot_cli_scene, which writes this in the engine's own format")
            parents.add(n.path)                                  # root-inclusive
            # …and the file's own dialect, because `parent=` above is written root-relative.
            parents.add(n.name if n.root_child else f"{n.parent}/{n.name}")
        dup: dict[str, int] = {}
        for n in sc.nodes:
            k = n.path.lower()
            dup[k] = dup.get(k, 0) + 1
            if dup[k] == 2:
                scan.add(rel, "duplicate-node",
                         f"two nodes are both called {n.path!r}", line=n.line,
                         hint="the second silently replaces the first at load time; rename one")
        for n in sc.nodes:
            if n.script_id and n.script_id not in all_ids:
                scan.add(rel, "unknown-ext-resource-id",
                         f"node {n.path!r} attaches script ExtResource({n.script_id!r}), which this "
                         f"scene never declares", line=n.line,
                         hint="add the [ext_resource type=\"Script\" …] block, or drop the script line")
            elif n.script_id and all_ids[n.script_id].type not in ("", "Script", "GDScript"):
                scan.add(rel, "wrong-resource-type",
                         f"node {n.path!r} attaches ExtResource({n.script_id!r}) as a script but it "
                         f"is type {all_ids[n.script_id].type!r}", line=n.line,
                         hint="a node's `script` property must reference a Script ext_resource")

        # --- every other resource reference in the node (properties + instance=). The `script`
        # key is skipped — it has its own two checks above. An id this file never declares is an
        # import failure, and --quit never loads an unreferenced scene, so it stays invisible.
        for n in sc.nodes:
            if n.instance_id and n.instance_id not in ids:
                scan.add(rel, "unknown-resource-ref",
                         f"node {n.path!r} instances ExtResource({n.instance_id!r}), which this "
                         f"scene never declares", line=n.line,
                         hint="add the [ext_resource type=\"PackedScene\" …] block for the scene "
                              "you are instancing, or drop the instance= attribute")
            for key, val in n.props.items():
                if key == "script":
                    continue
                for kind, rid in RES_REF_RE.findall(val):
                    pool = ids if kind == "ExtResource" else all_ids
                    if rid not in pool:
                        scan.add(rel, "unknown-resource-ref",
                                 f"node {n.path!r} property {key!r} references "
                                 f"{kind}({rid!r}), which this scene never declares", line=n.line,
                                 hint=f"add the matching [{kind.lower()}_resource … id=\"{rid}\"] "
                                      f"block, or drop the reference — the scene fails to import "
                                      f"without it")

        for c in sc.connections:
            if not c.signal:
                scan.add(rel, "bad-connection", "a [connection] block names no signal", line=c.line,
                         hint='[connection signal="pressed" from="Go" to="." method="on_go"]')
                continue
            src = sc.node_at(c.from_node)
            if src is None:
                scan.add(rel, "bad-connection",
                         f"[connection] source node {c.from_node!r} is not in this scene",
                         line=c.line,
                         hint="fix the from= path, or add the node (godot_cli_scene op=add)")
            elif c.method == "":
                scan.add(rel, "bad-connection",
                         f"[connection] {c.from_node}.{c.signal} has an empty method", line=c.line,
                         hint="a signal connected to nothing does nothing: name the handler")
            elif c.to_node not in ("", ".", "..") and sc.node_at(c.to_node) is None:
                scan.add(rel, "bad-connection",
                         f"[connection] target node {c.to_node!r} is not in this scene",
                         line=c.line, hint="fix the to= path")

    # --- scripts
    class_names: dict[str, str] = {}
    referenced: set[str] = set()
    for e in scan.scenes.values():
        for x in e.ext:
            if x.path:
                referenced.add(x.path)
    for s in scan.autoloads.values():
        referenced.add(s)
    if scan.main_scene:
        referenced.add(scan.main_scene)
    for f in _iter_files(project, SCRIPT_EXTS):
        rel, res = _rel(project, f), _res(project, f)
        info = scan_script(f, rel, res)
        scan.scripts[res] = info
        for r in info.refs:
            referenced.add(r)
            if not res_to_path(project, r).is_file():
                scan.add(rel, "missing-loaded-resource",
                         f'load("{r}") names a file that does not exist',
                         hint="create the resource, or guard with ResourceLoader.exists()")
        # Writes *and* reads of res:// are bugs no engine pass can see: headless validation runs
        # against a writable project dir, so both go green, and the failure only appears in the
        # exported game (res:// is read-only; imported-asset originals are not exported).
        # @tool scripts are editor context (res:// writable by design), and the harness/tests are
        # not shipped game code — all skipped.
        shipped_game_code = (not info.tool
                             and not rel.startswith("tools/gb_")
                             and not rel.endswith(("gb_assert.gd", "gb_lint.gd", "gb_harness.gd",
                                                   "gb_eval.gd", "gb_scene.gd"))
                             and not rel.startswith("tests/") and "/tests/" not in rel)
        if shipped_game_code:
            for ln in info.res_writes:
                scan.add(rel, "res-write-readonly",
                         f"writes to res:// at runtime — the exported game's res:// is read-only, "
                         f"so this save/load will fail there (it passes every headless pass)",
                         line=ln, severity="warning",
                         hint="persistent data belongs in user:// (FileAccess.open(\"user://…\", "
                              "FileAccess.WRITE)) — data_paths.rst: user:// is guaranteed writable "
                              "even in an exported project")
            for ln in info.res_reads:
                scan.add(rel, "res-read-imported",
                         f"reads an imported asset from res:// with FileAccess — the exported game "
                         f"ships only the .godot/imported/ copy, so this breaks there (it passes "
                         f"every headless pass)",
                         line=ln, severity="warning",
                         hint="use load()/ResourceLoader.load() instead — it resolves the imported "
                              "copy (import_process.rst); FileAccess only sees the un-imported "
                              "original, which the export does not include")
        if info.class_name:
            if info.class_name in class_names:
                scan.add(rel, "duplicate-class-name",
                         f"class_name {info.class_name} is already declared by {class_names[info.class_name]}",
                         hint="two scripts with the same global name make both unusable; rename one")
            else:
                class_names[info.class_name] = rel

    # --- assets and import state
    scan.assets = [_rel(project, f) for f in _iter_files(project, ASSET_EXTS)]
    gd_dir = project / ".godot"
    cache = gd_dir / "global_script_class_cache.cfg"
    scan.imported = gd_dir.is_dir()
    if not scan.imported:
        scan.add("project.godot", "not-imported",
                 "no .godot/ import cache: every class_name is unknown to the engine until import",
                 severity="warning",
                 hint="run godot_cli_import once before validating, or the lint reports a wall of "
                      "phantom 'identifier not found' errors")
    elif class_names:
        # Precise rather than mtime-based: an import is needed when a *declared class_name* is
        # missing from the engine's cache, not merely because some file was touched. Nagging the
        # agent into an import it does not need costs a whole engine pass and the GPU seat.
        known = cache.read_text(encoding="utf-8", errors="replace") if cache.is_file() else ""
        missing = sorted(n for n in class_names
                        if n not in known)
        if missing:
            scan.stale_import = True
            scan.add(".godot/global_script_class_cache.cfg", "stale-import",
                     "class_name(s) the engine does not know yet: " + ", ".join(missing[:8]),
                     severity="warning",
                     hint="run godot_cli_import — until the cache is rebuilt these read as "
                          "'Identifier not found' parse errors in files that are not the problem")

    # --- reachability (informational: dead weight, not breakage)
    used_names = _referenced_class_names(project, scan)
    for rel in (s.rel for s in scan.scripts.values()):
        target = "res://" + rel
        if target in referenced:
            continue
        info = scan.scripts[target]
        if info.class_name and info.class_name in used_names:
            continue
        if rel.startswith("tools/gb_") or rel.endswith(("gb_assert.gd", "gb_lint.gd",
                                                        "gb_harness.gd", "gb_eval.gd",
                                                        "gb_scene.gd")):
            continue
        if rel.startswith("tests/") or "/tests/" in rel:
            continue
        scan.orphans.append(rel)
    for res, sc in scan.scenes.items():
        if res in referenced or res == scan.main_scene:
            continue
        if any(res in s.refs for s in scan.scripts.values()):
            continue
        scan.unreachable.append(sc.rel)

    # `input_actions` alone is the number that lied: eight declared actions with empty `events`
    # lists count as eight and none of them can be pressed.
    counts = {"scenes": len(scan.scenes), "scripts": len(scan.scripts),
              "assets": len(scan.assets), "autoloads": len(scan.autoloads),
              "input_actions": len(scan.input_actions),
              "input_bound": sum(1 for ev in scan.input_actions.values() if ev)}
    counts["nodes"] = sum(len(s.nodes) for s in scan.scenes.values())
    counts["signals"] = sum(len(s.connections) for s in scan.scenes.values())
    scan.counts = counts
    scan.ok = not scan.errors()
    return scan


def _referenced_class_names(project: Path, scan: ProjectScan) -> set[str]:
    """Class names that appear as a bare identifier anywhere in the project's scripts.

    Conservative on purpose: a name we cannot find is reported as an orphan, which is an
    informational line, never a blocked milestone.
    """
    names = sorted({s.class_name for s in scan.scripts.values() if s.class_name}, key=len, reverse=True)
    if not names:
        return set()
    pats = [(n, re.compile(r"\b%s\b" % re.escape(n))) for n in names]
    out: set[str] = set()
    for s in scan.scripts.values():
        try:
            text = (project / s.rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for n, pat in pats:
            if n in out:
                continue
            if pat.search(text):
                out.add(n)
    return out


def project_fingerprint(project: Path) -> str:
    """A stable id for "the bytes the engine would read", to decide if a pass may be replayed.

    Covers exactly the inputs a headless verify pass depends on: scripts, scenes, resources,
    shaders, project.godot and export presets. Content-hashed, so touching a file without
    changing it does not force a re-run, and a rename with the same content does.
    """
    h = hashlib.sha256()
    project = Path(project)
    for f in _iter_files(project, SCRIPT_EXTS + SCENE_EXTS + RESOURCE_EXTS + (".gdshader",)):
        try:
            st = f.stat()
        except OSError:
            continue
        h.update(f.relative_to(project).as_posix().encode("utf-8", "replace"))
        h.update(b"\0")
        h.update(str(int(st.st_size)).encode())
        h.update(b"\0")
        try:
            h.update(hashlib.sha256(f.read_bytes()).hexdigest().encode())
        except OSError:
            h.update(b"?")
    for extra in ("project.godot", "export_presets.cfg"):
        p = project / extra
        if p.is_file():
            h.update(extra.encode())
            h.update(hashlib.sha256(p.read_bytes()).hexdigest().encode())
    return h.hexdigest()[:16]


# --------------------------------------------------------------------------- #
# the eval lane: turn a snippet into a runnable SceneTree script
# --------------------------------------------------------------------------- #
#: things a snippet must not be able to do from inside the engine lane. These are refused, not
#: merely discouraged: `godot_cli_eval` runs with no operator in the loop, and an engine pass that
#: can spawn processes is a second, unlogged shell. Anything else the game itself can do, it may do.
EVAL_DENY = (
    ("OS.execute", "spawning processes from the engine lane"),
    ("OS.create_process", "spawning processes from the engine lane"),
    ("OS.kill", "killing processes from the engine lane"),
    ("DirAccess.remove_absolute", "deleting outside the project"),
    ("DirAccess.make_dir_absolute", "creating directories outside the project"),
    ("OS.set_environment", "mutifying the harness environment"),
)

EVAL_CODE_MARKER = "# __GB_USER_CODE__"
_TOPLEVEL_RE = re.compile(r"^(func|class|@)\b")


class EvalRefused(ValueError):
    """Raised when a snippet cannot be run as written (and why)."""


def normalize_snippet(code: str) -> list[str]:
    """Re-indent a snippet to tab units.

    Godot 4.7 refuses a file that switches indentation style mid-block *and* complains "Used space
    character for indentation instead of tab as used before in the file" when a space-indented
    snippet is dropped into a tab-indented wrapper — measured here. Snippets arrive in whichever
    style the author's editor was set to, so the lane normalises to the template's own style
    (tabs) before composing, rather than handing the model a parse error for code that was fine.
    """
    out: list[str] = []
    for raw in (code or "").replace("\t", " " * 4).split("\n"):
        if not raw.strip():
            out.append("")
            continue
        stripped = raw.lstrip(" ")
        depth = (len(raw) - len(stripped)) // 4
        out.append("\t" * depth + stripped)
    while out and not out[-1]:
        out.pop()
    return out


def build_eval_source(template: str, code: str, *, scene: str = "", frames: int = 0,
                      timeout_s: float = 20.0) -> tuple[str, int, bool]:
    """Compose the generated eval script from the shipped template.

    Returns (source, offset, top_level). `offset` converts an engine-reported line in
    `tools/gb_eval_gen.gd` back to the agent's own line number: user line N lives at generated
    line `N + offset`, and is derived from the composed text rather than guessed, so the file:line
    the model is shown points at the code the model actually wrote.

    Two shapes, because they are two different questions: a *statement* (indented into
    `_gb_user()`) and a whole *script* (its own `func`s at top level, answering through
    `func _gb_user()`).
    """
    if not (code or "").strip():
        raise EvalRefused("nothing to evaluate")
    for frag, why in EVAL_DENY:
        if frag in code:
            raise EvalRefused(f"{frag} is refused in this lane ({why}); the project's own code may "
                              f"of course do it — use shell_run or a test if it is genuinely needed")
    raw_lines = code.replace("\r\n", "\n").split("\n")
    top = any(_TOPLEVEL_RE.match(l) for l in raw_lines)
    if top:
        if any(re.match(r"^\s*extends\b", l) for l in raw_lines):
            raise EvalRefused("a top-level `extends` is refused here — this lane already supplies "
                              "the SceneTree; drop the extends line")
        if any(re.match(r"^\s*func\s+_init\b", l) for l in raw_lines):
            raise EvalRefused("defining `_init` is refused here — it is this lane's entry point; "
                              "put the work in `func _gb_user()` and return the answer from it")
        payload = [l.rstrip() for l in raw_lines]
        while payload and not payload[-1].strip():
            payload.pop()
    else:
        payload = normalize_snippet(code)
        expr = code.strip()
        if ("\n" not in expr and not re.match(
                r"^(var|const|if|for|while|return|await|func|signal|pass|break|continue|match"
                r"|assert|print|@|self\.)", expr) and not re.search(r"[^<>!=]=[^=]", expr)):
            payload = ["return " + expr]          # a bare expression is the commonest case
        if not payload:
            raise EvalRefused("nothing to evaluate")
        if not any(l.strip().startswith("return ") for l in payload[::-1][:1]
                   if not l.startswith((" ", "\t"))):
            # a statement-only snippet must still answer, or Godot refuses to compile it with
            # "Not all code paths return a value" — an error about our wrapper, not their code
            payload = payload + ["return null"]

    src = template
    src = src.replace('const GB_SCENE := ""', f'const GB_SCENE := "{scene}"')
    src = src.replace('const GB_FRAMES := 0', f'const GB_FRAMES := {int(frames)}')
    src = src.replace('const GB_TIMEOUT := 20.0', f'const GB_TIMEOUT := {float(timeout_s):.1f}')

    lines = src.split("\n")
    try:
        stub = next(i for i, l in enumerate(lines) if l.startswith("func _gb_user("))
    except StopIteration:                                          # template drifted
        raise EvalRefused("the shipped gb_eval.gd template has no `func _gb_user()` stub")
    end = stub + 1
    while end < len(lines) and (not lines[end].strip() or lines[end].startswith(("\t", "    "))):
        end += 1
    if top:
        body: list[str] = []                                       # the author supplies _gb_user
    else:
        body = ["func _gb_user():"] + [("\t" + l) if l.strip() else "" for l in payload]
    first_user_line = (stub + 2) if body else 0                    # 1-based line in the new text
    lines[stub:end] = body + [""] if body else []
    out = "\n".join(lines).rstrip("\n")
    if top:
        out += "\n\n\n" + "\n".join(payload) + "\n"
        first_user_line = out[:out.index("\n\n\n" + payload[0])].count("\n") + 1
    else:
        out += "\n"
    offset = (first_user_line - 1) if first_user_line else out.count("\n")
    # the mapping is published in the file itself, so a human opening tools/gb_eval_gen.gd can
    # read the error line the engine printed and know which of their lines it was
    out = out.replace("const GB_SOURCE_OFFSET := 0", f"const GB_SOURCE_OFFSET := {offset}", 1)
    return out, offset, top
