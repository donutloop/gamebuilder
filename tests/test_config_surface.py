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
import unittest
from pathlib import Path

from gamebuilder.config import AppConfig

PKG = Path(__file__).resolve().parents[1] / "gamebuilder"

# Chains that legitimately leave the config object and land on a collaborator, plus names that
# are not our AppConfig at all. Add here only with a comment saying what it really is.
IGNORE: set[str] = {
    "cfg.llm.est",              # LLMClient attribute set at runtime, not config
    "cfg.llm.client",
    "client.cfg",               # LLMClient.cfg is LLMConfig — validated below via LLMConfig
}


def _chains(tree: ast.AST) -> list[tuple[str, list[str]]]:
    """Yield (dotted_name, attribute_path) for every chain rooted at a `cfg` attribute."""
    found: list[tuple[str, list[str]]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        parts: list[str] = []
        cur: ast.AST = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if not isinstance(cur, ast.Name):
            continue
        parts.append(cur.id)
        parts.reverse()
        if parts[0] != "cfg" and "cfg" not in parts[:-1]:
            continue
        i = len(parts) - 1 - parts[::-1].index("cfg")     # last `.cfg` in the chain
        tail = parts[i + 1:]
        if not tail:
            continue
        found.append((".".join(parts), tail))
    return found


def _members(cls: type) -> set[str]:
    """Field names + class attrs. `field(default_factory=...)` sets no class attribute, so
    hasattr() alone reports every factory-defaulted field as missing — which is how a naive
    version of this check produced 100% false positives."""
    names = {f.name for f in dataclasses.fields(cls)} if dataclasses.is_dataclass(cls) else set()
    return names | set(dir(cls))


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
        ann = getattr(cls, "__annotations__", {}).get(step)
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
            tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
            for dotted, tail in _chains(tree):
                if dotted in IGNORE:
                    continue
                checked += 1
                head = dotted.split(".")[:-len(tail)] if tail else []
                missing = _resolve(tail, _root(head, str(f.relative_to(PKG.parent))))
                if missing:
                    bad.append(f"{f.relative_to(PKG.parent)}: {dotted}  ->  no '{missing}'")
        self.assertEqual(bad, [], "config attributes that do not exist:\n" + "\n".join(bad))
        self.assertGreater(checked, 40, "the scanner stopped working — it should see real usage")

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
