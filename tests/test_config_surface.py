"""Static net over the config surface.

Bare `gamebuilder` once crashed instantly on `cfg.state_dir` — an attribute that has never
existed (`state_dir` lives on `cfg.paths`). Nothing caught it because every test and smoke check
ran from a checkout or through a different command, and the shell path was simply never
constructed. Typos in config paths fail at *runtime*, on the user's first keystroke, so they are
checked here statically instead.

Every `*.cfg.<chain>` in the package is resolved against the real dataclasses. New modules are
picked up automatically; there is nothing to keep in sync.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import os
import tempfile
import typing
import unittest
from pathlib import Path
from typing import Any

from gamebuilder.config import ALIASES, AppConfig, load_config

PKG = Path(__file__).resolve().parents[1] / "gamebuilder"

# Chains that legitimately leave the config object and land on a collaborator, plus names that
# are not our AppConfig at all. Add here only with a comment saying what it really is.
IGNORE: set[str] = {
    "cfg.llm.est",              # LLMClient attribute set at runtime, not config
    "cfg.llm.client",
    "client.cfg",               # LLMClient.cfg is LLMConfig — validated below via LLMConfig
}


def _dotted(expr: ast.AST) -> list[str] | None:
    """`self.cfg.godot` -> ['self','cfg','godot'], or None if it is not a plain name chain."""
    parts: list[str] = []
    cur: ast.AST = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return None
    parts.append(cur.id)
    parts.reverse()
    return parts


def _local_sections(tree: ast.AST) -> dict[str, list[list[str]]]:
    """Local aliases: `cfg = self.cfg.godot` binds `cfg` to the **godot section**.

    Without this the scanner reads a bare `cfg.binary` in `caps.py`, assumes `AppConfig`, and
    reports a field that has existed all along — which is how this net went red on code that was
    fine. An alias may bind several sections in one module (godot, then blender): the chain is
    accepted if *any* binding resolves, so a mistyped attribute is still caught."""
    out: dict[str, list[list[str]]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        tgt = node.targets[0]
        if not isinstance(tgt, ast.Name) or not tgt.id.endswith("cfg"):
            continue
        parts = _dotted(node.value)
        if not parts or "cfg" not in parts:
            continue
        i = len(parts) - 1 - parts[::-1].index("cfg")
        section = parts[i + 1:]
        if section and section not in out.setdefault(tgt.id, []):
            out[tgt.id].append(section)
    return out


def _chains(tree: ast.AST) -> list[tuple[str, int, list[list[str]]]]:
    """Yield (dotted_name, lineno, candidate attribute paths) for `cfg`-rooted chains.

    More than one candidate when the chain starts at a local alias: the plain reading and the
    section reading are both offered and the checker requires at least one to resolve."""
    aliases = _local_sections(tree)
    found: list[tuple[str, int, list[list[str]]]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        parts = _dotted(node)
        if parts is None:
            continue
        if parts[0] != "cfg" and "cfg" not in parts[:-1]:
            continue
        i = len(parts) - 1 - parts[::-1].index("cfg")     # last `.cfg` in the chain
        tail = parts[i + 1:]
        if not tail:
            continue
        cands: list[list[str]] = [tail]
        if len(parts) == 2 and parts[0] in aliases:
            cands += [sec + tail for sec in aliases[parts[0]]]
        found.append((".".join(parts), node.lineno, cands))
    return found


def _members(cls: type) -> set[str]:
    """Field names + class attrs. `field(default_factory=...)` sets no class attribute, so
    hasattr() alone reports every factory-defaulted field as missing — which is how a naive
    version of this check produced 100% false positives."""
    names = {f.name for f in dataclasses.fields(cls)} if dataclasses.is_dataclass(cls) else set()
    return names | set(dir(cls))


def _hints(cls: type) -> dict:
    """Real annotation objects.

    `gamebuilder/config.py` uses `from __future__ import annotations`, so
    `cls.__annotations__` holds *strings* ('GodotConfig') and the naive check stopped at the
    first step — `cfg.llm.base_url`, `cfg.paths.docs_dir` and every other section field was
    waved through as "cannot prove it wrong". Resolving the strings is what gives the net depth.
    """
    try:
        return dict(typing.get_type_hints(cls))
    except Exception:                              # noqa: BLE001 - unresolvable forward ref
        return {}


def _root(parts_before_cfg: list[str], filename: str) -> type:
    """Which dataclass the `cfg` in this chain actually refers to.

    `self.cfg` inside the LLM client is LLMConfig; `h.cfg` everywhere else is AppConfig. Assuming
    AppConfig for both turns the check into a false-positive machine, so the root is picked from
    the chain and the module rather than guessed."""
    from gamebuilder.config import LLMConfig
    if "client" in parts_before_cfg or "/llm/" in f"/{filename}/" or filename.startswith("llm"):
        return LLMConfig
    return AppConfig


def _resolve(path: list[str], root: type = AppConfig) -> str | None:
    """Return the first step that does not exist on the real class, or None."""
    cls: type = root
    for step in path:
        if step not in _members(cls):
            return step
        ann = _hints(cls).get(step)
        nxt = ann if isinstance(ann, type) else None
        if nxt is None or not dataclasses.is_dataclass(nxt):
            # property / method / Path / non-dataclass: stop walking — we cannot prove it wrong
            return None
        cls = nxt
    return None


class ConfigSurfaceTests(unittest.TestCase):
    def test_every_config_attribute_chain_resolves(self):
        bad: list[str] = []
        checked = 0
        for f in sorted(PKG.rglob("*.py")):
            rel = str(f.relative_to(PKG.parent))
            tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
            for dotted, lineno, cands in _chains(tree):
                if dotted in IGNORE:
                    continue
                checked += 1
                head = dotted.split(".")[:-len(cands[0])]
                misses: list[str] = []
                for path in cands:
                    missing = _resolve(path, _root(head, rel))
                    if missing is None:
                        misses = []
                        break                         # some reading of it is real
                    misses.append(missing)
                if misses:
                    bad.append(f"{rel}:{lineno}: {dotted}  ->  no '{misses[0]}'")
        self.assertEqual(bad, [], "config attributes that do not exist:\n" + "\n".join(bad))
        self.assertGreater(checked, 40, "the scanner stopped working — it should see real usage")

    def test_local_section_alias_still_catches_a_wrong_attribute(self):
        """The alias rule must not become a get-out-of-jail card for typos.

        `caps.py` binds `cfg = self.cfg.godot` / `self.cfg.blender` and then writes
        `cfg.xvfb_path`, `cfg.binary` — real fields the old scanner called missing. A name that
        exists on *neither* section has to stay a failure."""
        src = ("class C:\n"
               "    def probe(self):\n"
               "        cfg = self.cfg.godot\n"
               "        a = cfg.xvfb_path\n"
               "        cfg = self.cfg.blender\n"
               "        b = cfg.binary\n"
               "        c = cfg.editor_binary\n")
        tree = ast.parse(src)
        chains = {d: (lineno, cands) for d, lineno, cands in _chains(tree)}
        self.assertIn("cfg.xvfb_path", chains)
        self.assertIn("cfg.binary", chains)
        self.assertIn("cfg.editor_binary", chains)
        for dotted in ("cfg.xvfb_path", "cfg.binary"):
            lineno, cands = chains[dotted]
            self.assertTrue(any(_resolve(p, AppConfig) is None for p in cands),
                            f"{dotted} must resolve against a real section")
        lineno, cands = chains["cfg.editor_binary"]
        self.assertTrue(cands, "the alias candidate list disappeared")
        self.assertTrue(all(_resolve(p, AppConfig) is not None for p in cands),
                        f"{dotted} resolved on no binding and must be reported")

    def test_paths_helpers_are_where_the_code_expects_them(self):
        """The exact regression: `cfg.state_dir` instead of `cfg.paths.state_dir`."""
        p = AppConfig()
        self.assertFalse(hasattr(p, "state_dir"))
        self.assertTrue(hasattr(p.paths, "state_dir"))
        for attr in ("docs_dir", "sessions_dir", "logs_dir", "artifacts_dir"):
            self.assertTrue(hasattr(p.paths, attr), attr)

    def test_llm_config_fields_used_by_the_client_exist(self):
        from gamebuilder.config import LLMConfig
        c = LLMConfig()
        for attr in ("base_url", "model", "api_key", "context_tokens", "max_concurrency",
                     "enable_thinking", "thinking_style", "request_timeout_s",
                     "max_completion_tokens", "temperature"):
            self.assertTrue(hasattr(c, attr), attr)


class EnvironmentAliasTests(unittest.TestCase):
    """Every `GB_<NAME>` the product documents must move the field it names.

    A typo in the alias table is not an error, it is a silence: the operator's override is dropped, the
    run carries the default, and only someone's deployment profile notices. That is this file's own bug
    class — a name that resolves to nothing — one level up, so it is checked against the real
    `load_config` rather than by reading the table. The escape-ladder knobs (`GB_AUTOPILOT_STOP_AFTER_
    FAILURES` and friends) are the ones a person reaches for when a run will not stop, which is the worst
    possible place to discover that a name was never wired.
    """

    #: Names the loader handles elsewhere on purpose. `PROJECT`/`WORKSPACE` are overridden by an explicit
    #: workspace argument (AGENTS rule 7) and asserted in `test_core.WorkspacePrecedenceTests`; `API_KEY`
    #: is re-read after this loop from the variable *named by* `llm.api_key_env`, by design.
    HANDLED_ELSEWHERE = {"PROJECT", "WORKSPACE", "API_KEY"}

    def _probe(self, current: Any) -> tuple[str, Any]:
        """A value that cannot be mistaken for the default, and the parsed form it must arrive as."""
        if isinstance(current, bool):
            return ("0" if current else "1"), (not current)
        if isinstance(current, int):
            return "7", 7
        if isinstance(current, float):
            return "3.5", 3.5
        if isinstance(current, list):
            return "alpha, beta", ["alpha", "beta"]
        if isinstance(current, Path):
            return "/tmp/gb-alias-probe", Path("/tmp/gb-alias-probe")
        return "alias-probe-value", "alias-probe-value"

    def test_every_field_is_overridable_by_its_generic_name(self):
        """`GB_<SECTION>_<FIELD>` must arrive with the *right type*, for every field on the config object.

        The names-list coercion (`_INTS`/`_FLOATS`/`_BOOLS`) used to be the only path, and any field
        missing from those lists arrived as the raw string — so `GB_AUTOPILOT_RECORD_COSTS=0` set the
        cost-ledger governor to the truthy string "0" and the operator's "off" read as "on". A governor
        that cannot be switched off by the variable naming it is worse than no knob, because it is
        believed. Every field is checked, including the ones nobody thought to list.
        """
        from gamebuilder.config import _SECTIONS
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "probe"
            base = load_config(workspace=ws)
            checked = 0
            for sec, cls in _SECTIONS.items():
                for f in dataclasses.fields(cls):
                    current = getattr(getattr(base, sec), f.name)
                    if isinstance(current, (int, float, bool, str)) or isinstance(current, (list, tuple)):
                        pass
                    else:
                        continue                              # paths and friends: covered by the alias test
                    if f.name == "workspace" or f.name.endswith("_dir"):
                        continue
                    raw, want = self._probe(current)
                    name = f"GB_{sec.upper()}_{f.name.upper()}"
                    with self.subTest(name=name):
                        previous = os.environ.get(name)
                        os.environ[name] = raw
                        try:
                            got = getattr(getattr(load_config(workspace=ws), sec), f.name)
                        finally:
                            if previous is None:
                                os.environ.pop(name, None)
                            else:
                                os.environ[name] = previous
                        self.assertEqual(got, want,
                                         f"{name}={raw!r} left {sec}.{f.name} as {got!r} "
                                         f"({type(got).__name__}) — the override did not land as a "
                                         f"{type(current).__name__}")
                        self.assertEqual(type(got), type(current),
                                         f"{name} changed the type of {sec}.{f.name}; a truthy string "
                                         f"standing in for a bool is how an 'off' becomes an 'on'")
                        checked += 1
            self.assertGreater(checked, 100, "the sweep found almost nothing to check")


    def test_every_documented_env_alias_arrives(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "probe"
            base = load_config(workspace=ws)
            checked = 0
            for name, (sec, key) in ALIASES.items():
                if name in self.HANDLED_ELSEWHERE:
                    continue
                with self.subTest(alias="GB_" + name):
                    current = getattr(getattr(base, sec), key)
                    raw, want = self._probe(current)
                    previous = os.environ.get("GB_" + name)
                    os.environ["GB_" + name] = raw
                    try:
                        cfg = load_config(workspace=ws)
                    finally:
                        if previous is None:
                            os.environ.pop("GB_" + name, None)
                        else:
                            os.environ["GB_" + name] = previous
                    got = getattr(getattr(cfg, sec), key)
                    self.assertEqual(got, want,
                                     f"GB_{name} was set to {raw!r} and the config still says {got!r} "
                                     f"— the alias does not reach {sec}.{key}")
                    checked += 1
            self.assertGreater(checked, 30, "the table went missing and the loop proved nothing")



class EmptyValueMergeTests(unittest.TestCase):
    """An empty string in a config file is nobody answering — not a withdrawal.

    Reproduced from the `snake_03122026` box: a project `.gamebuilder/config.json` carrying
    `"binary": ""` (written by something dumping defaults, never edited by a person) silently
    un-pinned the Godot the operator had pinned in `~/.config/gamebuilder/config.json`. The
    resolver then fell through to `detect.find_godot_binary` — PATH, then a depth-3 sweep of the
    home directory — and the whole run booted an engine *nobody chose*, with no line anywhere
    saying that the pin had been dropped. Same failure family as rule 7 (name the override rather
    than swallowing it), one level down: file-over-file instead of env-over-file.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-cfg-"))
        self.ws = self.tmp / "proj"
        (self.ws / ".gamebuilder").mkdir(parents=True)
        self.home = self.tmp / "home"
        (self.home / ".config" / "gamebuilder").mkdir(parents=True)
        self._home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        self._saved = {k: os.environ.get(k) for k in
                       ("GB_GODOT_BIN", "GB_GODOT_PATH", "GB_GODOT_BINARY", "GODOT_BIN", "GODOT_PATH")}

    def tearDown(self):
        os.environ["HOME"] = self._home
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _files(self, user: dict, project: dict) -> None:
        (self.home / ".config" / "gamebuilder" / "config.json").write_text(
            json.dumps(user), encoding="utf-8")
        (self.ws / ".gamebuilder" / "config.json").write_text(json.dumps(project), encoding="utf-8")

    def test_an_empty_value_may_not_un_pin_a_binary_another_file_named(self):
        self._files({"godot": {"binary": "/opt/pinned/Godot_v4.7.2"}},
                    {"godot": {"binary": "", "renderer": "forward_plus"}})
        with self.assertLogs("gamebuilder.config", level="WARNING") as cap:
            cfg = load_config(self.ws)
        self.assertEqual(cfg.godot.binary, "/opt/pinned/Godot_v4.7.2",
                         "the box silently changed engine because a file said nothing")
        self.assertEqual(cfg.godot.renderer, "forward_plus",
                         "a real value in the same file still merges — this is a clobber rule, not a freeze")
        self.assertIn("ignoring the empty godot.binary", " ".join(cap.output),
                      "the refusal has to be a line the operator sees, not a behaviour")

    def test_the_path_fields_get_the_same_protection(self):
        """`Path("")` is `.`, so an empty value here is worse than a wrong one: it repoints the
        workspace at the current directory."""
        self._files({"paths": {"state_dir": "/opt/state"}}, {"paths": {"state_dir": ""}})
        cfg = load_config(self.ws)
        self.assertEqual(str(cfg.paths.state_dir), "/opt/state")

    def test_the_environment_is_still_the_operators_voice(self):
        """The rule is about files second-guessing files. The operator's own environment is an act
        of will and wins outright — rule 7's precedence, unchanged."""
        self._files({"godot": {"binary": "/opt/pinned/Godot"}}, {"godot": {"binary": ""}})
        os.environ["GB_GODOT_BIN"] = "/opt/operator/Godot"
        self.assertEqual(load_config(self.ws).godot.binary, "/opt/operator/Godot")

    def test_an_empty_env_var_is_no_opinion_at_all(self):
        self._files({"godot": {"binary": "/opt/pinned/Godot"}}, {})
        os.environ["GB_GODOT_BIN"] = ""
        self.assertEqual(load_config(self.ws).godot.binary, "/opt/pinned/Godot")

    def test_a_field_nobody_set_may_still_be_set_from_a_file(self):
        """The guard must never refuse a *setting* — only a clobber. `binary` defaults to "" (probe),
        so the first non-empty value must always land."""
        self._files({}, {"godot": {"binary": "/opt/from/project"}})
        self.assertEqual(load_config(self.ws).godot.binary, "/opt/from/project")

    def test_a_bool_and_a_number_are_not_touched_by_the_rule(self):
        """`false` and `0` are answers. Only an empty *string* over a *set* value is refused, so the
        documented off-switches (`GB_...=0`, `"allow_shell": false`) must keep working."""
        self._files({"safety": {"allow_shell": True}}, {"safety": {"allow_shell": False}})
        self.assertFalse(load_config(self.ws).safety.allow_shell)
        self._files({"godot": {"min_fps": 60}}, {"godot": {"min_fps": 0}})
        self.assertEqual(load_config(self.ws).godot.min_fps, 0)



if __name__ == "__main__":
    unittest.main(verbosity=2)
