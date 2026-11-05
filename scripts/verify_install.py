"""Prove the install is real, isolated and complete — run by `make verify`.

An installed CLI fails differently from a checked-out one: a missing subpackage or a template
that never made it into the wheel is invisible until someone on a fresh machine tries to verify
a build. So the install target checks exactly those wheel-specific failure modes:

* the interpreter is a private prefix, not system ``dist-packages`` (isolation);
* every module the CLI imports is importable from the installed tree (``mcp`` was once omitted
  from ``[tool.setuptools] packages`` and only broke for installed users);
* the engine harnesses shipped inside the package, because ``godot_cli`` copies them into the
  target project at runtime and a silent miss takes the whole verify lane with it.
"""

from __future__ import annotations

import importlib
import importlib.resources as res
import sys

NEED_MODULES = ["gamebuilder.caps", "gamebuilder.cli", "gamebuilder.config", "gamebuilder.detect",
                "gamebuilder.harness", "gamebuilder.mcp.client", "gamebuilder.core.agent",
                "gamebuilder.core.context", "gamebuilder.safety.guard", "gamebuilder.tools.base",
                "gamebuilder.tools.godot_cli", "gamebuilder.ui.repl", "gamebuilder.util.procs"]
NEED_TEMPLATES = [("templates/godot", ["gb_harness.gd", "gb_lint.gd", "gb_assert.gd"]),
                  ("templates/blender", ["generate_mesh.py", "generate_batch.py"])]


def main() -> int:
    fails: list[str] = []
    print(f"  interpreter : {sys.prefix}")
    if "dist-packages" in sys.prefix or "site-packages" not in (sys.prefix + "".join(sys.path)):
        if "/usr/lib/python" in sys.prefix:
            fails.append(f"install is running from system python ({sys.prefix})")

    import gamebuilder
    print(f"  package     : {gamebuilder.__file__}")
    print(f"  version     : {gamebuilder.__version__}")
    if "/usr/lib" in (gamebuilder.__file__ or ""):
        fails.append("gamebuilder resolved to system site-packages, not the private venv")

    for name in NEED_MODULES:
        try:
            mod = importlib.import_module(name)
        except Exception as exc:                                # noqa: BLE001
            fails.append(f"{name} failed to import: {type(exc).__name__}: {exc}")
            continue
        if "/usr/lib" in (mod.__file__ or ""):
            fails.append(f"{name} came from system python")
    print(f"  modules     : {len(NEED_MODULES)} import-checked")

    for sub, files in NEED_TEMPLATES:
        try:
            base = res.files("gamebuilder").joinpath(sub)
        except Exception as exc:                                # noqa: BLE001
            fails.append(f"templates/{sub} missing from the package: {exc}")
            continue
        for f in files:
            if not (base / f).is_file():
                fails.append(f"template {sub}/{f} did not ship — the engine lane would be dead "
                             f"for installed users")
        print(f"  templates   : {sub} × {len(files)} checked")

    if fails:
        print("\n  install is NOT usable:")
        for f in fails:
            print(f"    ✗ {f}")
        return 1
    print("\n  ok: isolated prefix, all modules import, engine harnesses shipped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
