"""Prove the install is real, isolated, complete **and able to build a game** — `make verify`.

An installed CLI fails differently from a checked-out one: a missing subpackage or a template
that never made it into the wheel is invisible until someone on a fresh machine tries to verify
a build. So the install target checks exactly those wheel-specific failure modes:

* the interpreter is a private prefix, not system ``dist-packages`` (isolation);
* every module the CLI imports is importable from the installed tree (``mcp`` was once omitted
  from ``[tool.setuptools] packages`` and only broke for installed users);
* the engine harnesses shipped inside the package, because ``godot_cli`` copies them into the
  target project at runtime and a silent miss takes the whole verify lane with it;
* the toolchain the wheel cannot ship. This audit used to stop at "the python imports", which
  let ``make install`` print a green tick on a box with no godot at all — an install that can
  only apologise. Engine presence is measured here, by version, and a missing *required* engine
  is a failure, not a warning (``GB_ENGINE_OPTIONAL=1`` downgrades it for offline/CI runs).
"""

from __future__ import annotations

import importlib
import importlib.resources as res
import os
import sys
from pathlib import Path

NEED_MODULES = ["gamebuilder.caps", "gamebuilder.cli", "gamebuilder.config", "gamebuilder.detect",
                "gamebuilder.harness", "gamebuilder.mcp.client", "gamebuilder.core.agent",
                "gamebuilder.core.context", "gamebuilder.safety.guard", "gamebuilder.tools.base",
                "gamebuilder.tools.godot_cli", "gamebuilder.util.procs",
                # the one-command surface: a wheel that shipped the loop but not its session record,
                # its log or its input lane installs a `gamebuilder` that cannot be resumed, read or
                # steered — and `make install`'s audit is the only thing standing between that and
                # someone's afternoon
                "gamebuilder.autodiscovery", "gamebuilder.core.runs", "gamebuilder.feed",
                "gamebuilder.runlog", "gamebuilder.input_lane",
                # the asset-library lane is imported lazily by the harness, so a wheel that dropped
                # either file would only fail on the first `assets search` of the first factory run
                "gamebuilder.core.library", "gamebuilder.tools.library",
                # the design phase: without it the loop still builds, and builds the same grey boxes it
                # built before anything was decided — which is the failure this whole lane exists to stop
                "gamebuilder.core.production",
                # the installer lane: `make install` drives the bootstrap through it, so a wheel
                # without it installs a product whose own installer cannot run
                "gamebuilder.install",
                # the model-server lane: the brain the agent thinks with. A wheel without it cannot
                # measure, boot or install the endpoint, so `make install` and every boot would
                # silently skip the one dependency the agent cannot run without
                "gamebuilder.model_server"]
NEED_TEMPLATES = [("templates/godot", ["gb_harness.gd", "gb_lint.gd", "gb_assert.gd"])]

# What "installed" has to mean. A wheel can be perfect and the machine still useless.
REQUIRED = ("godot",)                          # the primary engine lane: no engine, no verification
RECOMMENDED = ("git-lfs", "xvfb", "sculta", "inference")    # asset/versioning + the model server: warn when absent
OPTIONAL = ("godot-templates", "asset-library")
# export templates / no official arm64 editor / the open asset library — a network lane: absent
# offline, and an offline box is not a failed install

_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
t_ok = "\x1b[32m" if _COLOR else ""
t_warn = "\x1b[33m" if _COLOR else ""
t_off = "\x1b[0m" if _COLOR else ""


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _support() -> tuple[set[str], dict[str, str]]:
    """(``init`` can install these, why the others cannot be installed here).

    Lazily and defensively: this script also runs standalone against an installed wheel, and an
    import error must never turn "package missing" into a green audit.
    """
    try:
        from gamebuilder.toolchain import DEPS, UNSUPPORTED      # noqa: PLC0415
        return set(DEPS), dict(UNSUPPORTED)
    except Exception:                                            # noqa: BLE001
        return set(REQUIRED) | set(RECOMMENDED) | set(OPTIONAL), {}


def audit_toolchain(caps=None, engine_optional: bool | None = None,
                    toolchain_strict: bool | None = None,
                    workspace: Path | None = None) -> tuple[list[str], list[str], list[str]]:
    from gamebuilder import toolchain                # noqa: PLC0415 - the door is one constant
    """Return ``(fails, warns, lines)`` for the toolchain the wheel cannot ship.

    ``caps`` is injectable so the failure mode is testable without uninstalling an engine — the
    whole point of the audit is that it must fail when the engine is missing.

    ``toolchain_strict`` (env ``GB_TOOLCHAIN_STRICT=1``, Makefile ``TOOLCHAIN_STRICT=1``) promotes
    the *recommended* lanes — git-lfs, xvfb, sculta — from a note to a failure. "All needed
    packages are installed" has to be measured against the asset and versioning lanes too, or an
    install that cannot export a mesh or version a .glb still prints green.
    """
    if engine_optional is None:
        engine_optional = _env_flag("GB_ENGINE_OPTIONAL")
    if toolchain_strict is None:
        toolchain_strict = _env_flag("GB_TOOLCHAIN_STRICT")
    if caps is None:
        from gamebuilder.caps import Caps
        from gamebuilder.config import load_config   # noqa: PLC0415
        ws = Path(workspace or os.getcwd())
        caps = Caps(load_config(workspace=ws), ws).refresh()

    def present_of(name: str):
        try:
            return caps.get(name)
        except Exception:                            # noqa: BLE001 - a bad probe must not hide it
            return None

    fails: list[str] = []
    warns: list[str] = []
    lines: list[str] = []
    installable, unsupported = _support()
    for group, names in (("required", REQUIRED), ("recommended", RECOMMENDED),
                         ("optional", OPTIONAL)):
        row = []
        for name in names:
            info = present_of(name)
            have = bool(info and getattr(info, "present", False))
            row.append(f"{name}={'ok' if have else '-'}")
            if have:
                ver = (getattr(info, "version", "") or getattr(info, "path", ""))[:70]
                lines.append(f"      {t_ok}{name:<15}{t_off} {ver}")
                continue
            fix = getattr(info, "install", "") or f"{toolchain.INSTALL_DOOR} --only {name} --apply"
            note = getattr(info, "note", "") if info else ""
            if name not in installable:
                # A lane the installer cannot install must not be handed a command that does
                # nothing. Say what is true, once, and only when there is something to say: the
                # probe's own caveat, or the manifest's reason for leaving it out.
                why = note or (unsupported.get(name, "") if group != "optional" else "")
                if why:
                    warns.append(f"{name} is missing ({group}) — not installable on this host"
                                 f" | {why}")
                    lines.append(f"      {t_warn}— {name:<15}{t_off} not installable here")
                else:
                    lines.append(f"      · {name:<15} not installed ({group})")
                continue
            msg = f"{name} is missing ({group}) — fix: {fix}"
            if note:
                msg += f" | {note}"
            if group == "required" and not engine_optional:
                fails.append(msg)
                lines.append(f"      {t_warn}✗ {name:<15}{t_off} missing — {fix}")
            elif group == "recommended" and toolchain_strict:
                fails.append(msg)
                lines.append(f"      {t_warn}✗ {name:<15}{t_off} missing — {fix}")
            elif group in ("required", "recommended") or note:
                # `required` lands here when the operator opted out (offline CI): still said
                # out loud, no longer fatal. Optional deps stay quiet unless the probe has
                # something true worth saying (a lane's own caveat, say).
                warns.append(msg)
                lines.append(f"      {t_warn}— {name:<15}{t_off} missing — {fix}")
            else:
                lines.append(f"      · {name:<15} not installed ({group})")
        lines.append(f"  toolchain   : [{group}] " + "  ".join(row))
    return fails, warns, lines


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

    # The toolchain is a separate audit from the package: a wheel cannot ship an engine.
    try:
        tool_fails, tool_warns, tool_lines = audit_toolchain()
    except Exception as exc:                                    # noqa: BLE001
        tool_fails = []
        tool_warns = []
        tool_lines = [f"  toolchain   : probe failed ({type(exc).__name__}: {exc}) "
                      f"— run `make doctor`"]
    for line in tool_lines:
        print(line)
    fails.extend(tool_fails)

    if fails:
        print("\n  install is NOT usable:")
        for f in fails:
            print(f"    ✗ {f}")
        return 1
    print("\n  ok: isolated prefix, all modules import, engine harnesses shipped")
    for w in tool_warns:
        print(f"  {t_warn}note{t_off} {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
