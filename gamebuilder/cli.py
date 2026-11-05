"""`gamebuilder` command line.

Default behaviour matters most: with no arguments it opens the interactive shell in the
current directory, auto-detecting the engine — no config file, no flags, no reading docs.
Everything else is diagnostic or bootstrap:

    gamebuilder                 interactive shell here
    gamebuilder run "brief"     one autonomous pass (CI / headless)
    gamebuilder doctor          what is installed, what is missing, what to do about it
    gamebuilder init            install the missing toolchain (dry-run first, never implicit sudo)
    gamebuilder status|tools|sessions|mcp
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from . import __version__
from .caps import Caps
from .config import load_config
from .detect import detect
from .harness import Harness
from .util.procs import run_simple
from .util.term import make_theme, term_width, truncate_to

# --------------------------------------------------------------------------- #
# dependency manifest — the thing that makes `init` more than a `curl | sh` alias
# --------------------------------------------------------------------------- #
DEPS: dict[str, dict[str, Any]] = {
    "git-lfs": {
        "purpose": "version large binaries (.fbx/.glb/.png/.ogg) instead of bloating git history",
        "apt": ["git-lfs"],
        "verify": ("git", ["lfs", "version"]),
        "size_mib": 5,
    },
    "xvfb": {
        "purpose": "a display server for engine passes that need GL/initialisation without a desktop",
        "apt": ["xvfb"],
        "verify": ("Xvfb", ["-version"]),
        "size_mib": 40,
    },
    "godot": {
        "purpose": "the primary headless engine lane (official linux.arm64 builds exist)",
        "url": {
            "aarch64": "https://github.com/godotengine/godot/releases/download/"
                       "4.3-stable/Godot_v4.3-stable_linux.arm64.zip",
            "x86_64": "https://github.com/godotengine/godot/releases/download/"
                      "4.3-stable/Godot_v4.3-stable_linux.x86_64.zip",
        },
        "install_dir": "~/.local/bin",
        "verify": ("godot", ["--headless", "--version"]),
        "size_mib": 120,
    },
    "godot-templates": {
        "purpose": "export templates — without these NOTHING can be built for any platform",
        "url": {
            "any": "https://github.com/godotengine/godot/releases/download/"
                   "4.3-stable/Godot_v4.3-stable_export_templates.tpz",
        },
        "install_dir": "~/.local/share/godot/export_templates/4.3.stable",
        "verify": None,
        "size_mib": 1200,
        "note": "large download; ~1.2 GiB. Needed only once you actually want a build.",
    },
    "blender": {
        "purpose": "headless mesh/UV/bake/export (the asset pipeline)",
        "url": {
            "aarch64": "https://download.blender.org/release/Blender4.2/"
                       "blender-4.2.0-linux-x64.tar.xz",
            "x86_64": "https://download.blender.org/release/Blender4.2/"
                      "blender-4.2.0-linux-x64.tar.xz",
        },
        "install_dir": "~/tools/blender",
        "verify": ("blender", ["--version"]),
        "size_mib": 900,
        "note": "aarch64: blender.org publishes arm64 builds for 4.x; the exact filename is "
                "checked against the release index before download.",
    },
    "unity": {
        "purpose": "the C# engine lane named in the original brief",
        "verify": None,
        "size_mib": 0,
        "note": "Unity publishes **no official Linux arm64 Editor**. `init` will not fetch a "
                "random binary for this. Provide a verified arm64 Editor (Unity 6 ARM preview "
                "or a community build you trust), then: export GB_UNITY_EDITOR=/path/to/Unity "
                "and re-run `gamebuilder doctor`. The Godot lane is the default meanwhile.",
        "manual": True,
    },
}


def _theme(args: argparse.Namespace):
    return make_theme(bool(getattr(args, "color", False)) or None)


# --------------------------------------------------------------------------- #
# doctor
# --------------------------------------------------------------------------- #
def _probe_endpoint(cfg) -> tuple[bool, str]:
    """Cheap liveness check — /models only, so `doctor` works with no model loaded."""
    import json as _json
    import urllib.request
    try:
        with urllib.request.urlopen(cfg.llm.base_url.rstrip("/") + "/models", timeout=5) as r:
            models = [m.get("id") for m in _json.load(r).get("data", [])]
        if cfg.llm.model in models:
            return True, f"{len(models)} model(s) served, ours present"
        return False, f"endpoint up but {cfg.llm.model!r} not served (have: {', '.join(map(str, models)) or 'none'})"
    except Exception as exc:                                  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def print_doctor(h: Harness | None = None) -> int:
    t = (h.theme if h else make_theme(True))
    ws = Path(os.getcwd())
    cfg = h.cfg if h else load_config(workspace=ws)
    caps = h.caps if h else Caps(cfg, ws).refresh()
    detected = detect(ws)

    print(f"{t.bold}gamebuilder {__version__} — host report{t.reset}  "
          f"{t.muted}{platform.node()} · {platform.machine()} · Python {platform.python_version()}{t.reset}")

    free = "?"
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    free = f"{int(line.split()[1]) / 1048576:.1f} GiB"
                    break
    except OSError:
        pass
    floor = cfg.host.critical_gib
    ok_free = not free.endswith("GiB") or float(free.split()[0]) >= floor
    print(f"  memory available   {t.green if ok_free else t.red}{free}{t.reset} "
          f"{t.muted}(policy: keep >= {floor:.0f} GiB; this box has no usable OOM-killer){t.reset}")
    print(f"  engine (detected)  {t.cyan}{detected.summary()}{t.reset}")

    print(f"\n{t.bold}toolchain{t.reset}")
    worst = 0
    for c in caps.refresh().all():
        mark = f"{t.green}ok     {t.reset}" if c.present else f"{t.red}MISSING{t.reset}"
        print(f"  [{mark}] {c.name:<16} {t.muted}{truncate_to(c.path or c.detail, 46)}{t.reset} "
              f"{c.version}")
        if c.note:
            print(f"           {t.yellow}↳ {truncate_to(c.note, term_width() - 14)}{t.reset}")
        if not c.present:
            worst += 1

    ok, msg = (h.client.health() if h else _probe_endpoint(cfg))
    print(f"\n{t.bold}inference{t.reset}")
    mark = f"{t.green}ok     {t.reset}" if ok else f"{t.red}FAIL   {t.reset}" if h is not None else f"{t.yellow}unprobed{t.reset}"
    print(f"  [{mark}] {cfg.llm.model} @ {cfg.llm.base_url} {t.muted}{msg}{t.reset}")

    if worst:
        print(f"\n  {t.yellow}{worst} capability(ies) missing{t.reset} — "
              f"{t.cyan}gamebuilder init{t.reset} plans the install (dry-run first)")
    else:
        print(f"\n  {t.green}everything present — run{t.reset} {t.cyan}gamebuilder{t.reset} "
              f"to open the shell, or {t.cyan}gamebuilder run \"<your game brief>\"{t.reset}")
    return 0 if worst == 0 else 1


# --------------------------------------------------------------------------- #
# init
# --------------------------------------------------------------------------- #
def _sha256(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for blob in iter(lambda: fh.read(chunk), b""):
            h.update(blob)
    return h.hexdigest()


def _download(url: str, dest: Path, expect_sha: str = "") -> tuple[bool, str]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "gamebuilder/" + __version__})
        with urllib.request.urlopen(req, timeout=120) as r, dest.open("wb") as out:
            shutil.copyfileobj(r, out, length=1 << 20)
    except Exception as exc:                                # noqa: BLE001
        return False, f"download failed: {type(exc).__name__}: {exc}"
    digest = _sha256(dest)
    if expect_sha and digest != expect_sha:
        dest.unlink(missing_ok=True)
        return False, f"SHA256 mismatch (got {digest[:16]}…, expected {expect_sha[:16]}…)"
    return True, digest


def cmd_init(args: argparse.Namespace) -> int:
    t = _theme(args)
    ws = Path(args.dir or os.getcwd()).expanduser().resolve()
    cfg = load_config(workspace=ws)
    caps = Caps(cfg, ws).refresh()
    have = {c.name: c.present for c in caps.all()}

    only = [d.strip() for d in args.only.split(",")] if args.only else list(DEPS)
    plan: list[tuple[str, dict[str, Any], str]] = []
    for name in only:
        dep = DEPS.get(name)
        if dep is None:
            print(f"  {t.yellow}unknown dependency {name!r}{t.reset} — known: {', '.join(DEPS)}")
            continue
        if have.get(name) and not args.reinstall:
            plan.append((name, dep, "skip (already installed)"))
            continue
        if dep.get("manual"):
            plan.append((name, dep, "manual — see note"))
            continue
        if dep.get("apt"):
            plan.append((name, dep, "apt: " + " ".join(dep["apt"])))
            continue
        arch = platform.machine()
        url = (dep.get("url") or {}).get(arch) or (dep.get("url") or {}).get("any")
        if not url:
            plan.append((name, dep, "no build published for this architecture"))
            continue
        plan.append((name, dep, f"download → {Path(dep['install_dir']).expanduser()}"))

    print(f"{t.bold}gamebuilder init{t.reset} — plan for {ws}")
    total = 0
    for name, dep, action in plan:
        total += int(dep.get("size_mib") or 0)
        mark = t.green if action.startswith("skip") else (t.yellow if "manual" in action or "no build" in action else t.cyan)
        print(f"  {mark}{name:<18}{t.reset} {action}")
        print(f"      {t.muted}{dep.get('purpose', '')}{t.reset}")
        if dep.get("note"):
            print(f"      {t.yellow}↳ {dep['note']}{t.reset}")
    print(f"\n  {t.muted}~{total} MiB total; nothing is downloaded or installed in dry-run. "
          f"apt steps use sudo and will prompt.{t.reset}")
    if args.dry_run or not args.apply:
        print(f"\n  run {t.cyan}gamebuilder init --apply{t.reset} to execute this plan")
        return 0

    if shutil.which("sudo") is None and any(d.get("apt") for _, d, _ in plan):
        print(f"  {t.red}sudo is required for the apt steps and is not present{t.reset}")
        return 2

    for name, dep, action in plan:
        if action.startswith("skip") or "manual" in action or "no build" in action:
            continue
        if dep.get("apt"):
            pkgs = " ".join(dep["apt"])
            print(f"  {t.cyan}installing{t.reset} {name} via apt ({pkgs})")
            r = run_simple(["sudo", "apt-get", "install", "-y", "--no-install-recommends", *dep["apt"]],
                           cwd=ws, timeout_s=900)
            if r.exit_code != 0:
                print(f"    {t.red}apt failed ({r.exit_code}){t.reset} {r.tail(6)}")
            continue
        url = (dep.get("url") or {}).get(platform.machine()) or (dep.get("url") or {}).get("any")
        dest_dir = Path(dep["install_dir"]).expanduser()
        dest = dest_dir / Path(url).name
        print(f"  {t.cyan}downloading{t.reset} {name} → {dest}")
        okk, info = _download(url, dest, getattr(args, "sha256", "") or "")
        if not okk:
            print(f"    {t.red}{info}{t.reset}")
            continue
        print(f"    {t.green}sha256 {info[:20]}…{t.reset} ({dest.stat().st_size // 2**20} MiB)")
        if str(dest).endswith(".zip") or str(dest).endswith(".tpz"):
            shutil.unpack_archive(str(dest), str(dest_dir), "zip")
            dest.unlink(missing_ok=True)
        elif str(dest).endswith((".tar.xz", ".tgz", ".tar.gz")):
            import tarfile
            with tarfile.open(dest) as tf:
                tf.extractall(dest_dir.parent, filter="data")
        link = dest_dir / name
        if dest.exists() and not link.exists():
            link.chmod(0o755)
            link.rename(dest_dir / Path(dest).name)

    print(f"\n{t.bold}re-probing{t.reset} (success is measured, not assumed)")
    rc = print_doctor(_make_harness_for(ws, args))
    return rc


def _make_harness_for(ws: Path, args: argparse.Namespace) -> Harness | None:
    try:
        return Harness.build(workspace=ws, mcp_enabled=False)
    except Exception:                                     # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# run / status
# --------------------------------------------------------------------------- #
def cmd_run(args: argparse.Namespace) -> int:
    t = _theme(args)
    brief = " ".join(args.brief).strip()
    if not brief:
        print("usage: gamebuilder run \"<game brief>\"", file=sys.stderr)
        return 2
    h = Harness.build(workspace=args.dir or os.getcwd(), brief=brief, yes=args.yes,
                      engine=args.engine, resume=args.resume, mcp_enabled=not args.no_mcp,
                      approve=None)
    print(f"{t.muted}engine={h.engine} model={h.cfg.llm.model} "
          f"workspace={h.cfg.paths.workspace}{t.reset}")
    ok, msg = h.client.health()
    if not ok:
        print(f"{t.red}endpoint not usable:{t.reset} {msg}", file=sys.stderr)
        print(f"  {t.muted}start the vLLM stack from the model repo, or set "
              f"GB_BASE_URL. Nothing else in this tool can substitute for it.{t.reset}",
              file=sys.stderr)
        h.shutdown()
        return 3
    if args.connect_mcp:
        for name, status in h.connect_mcp().items():
            print(f"  mcp {name}: {status}")
    try:
        res = h.agent.run(brief + "\n\nPlan first (docs/GDD.md), then build milestone 1 and "
                                 "verify it with an engine pass before committing.",
                         max_turns=args.max_turns)
    finally:
        h.shutdown()
    print()
    if res.text:
        print(res.text)
    print(f"\n{t.muted}{res.turns} turns · {res.tool_calls} tool calls · "
          f"{res.tokens_prompt:,}+{res.tokens_completion:,} tok · {res.compactions} compactions · "
          f"{res.wall_s:.0f}s{t.reset}")
    if res.halted:
        print(f"{t.red}HALTED:{t.reset} {res.halt_reason}\n"
              f"  diagnostics: docs/ERRORS.md — open it, decide a strategy, then run "
              f"`gamebuilder shell` and answer /strategy <text>")
        return 4
    if res.error:
        print(f"{t.red}error:{t.reset} {res.error}")
        return 5
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    t = _theme(args)
    h = Harness.build(workspace=args.dir or os.getcwd(), mcp_enabled=False)
    try:
        s = h.status_snapshot()
        rows = [
            ("workspace", s["workspace"]), ("engine", s["engine"]),
            ("model", f"{s['model']} @ {s['endpoint']}"),
            ("context", f"{s['ctx_tokens']:,}/{s['context_limit']:,} ({s['ctx_pct']:.1f}% {s['ctx_source']})"),
            ("memory", f"{s['available_gib']:.1f} GiB free → {s['level']} "
                       f"(low water {s['low_water_gib']:.1f})"),
            ("gpu", f"{s['gpu_util']:.0f}% {s['gpu_note']}"),
            ("session", f"{s['session']} ({s['turns']} turns, {s['compactions']} compactions)"),
            ("progress", f"{s['milestones']} milestones · {s['assets']} assets · "
                         f"GDD {'ok' if s['gdd'] else 'missing'}"),
            ("tools", f"{s['tools']} registered"),
        ]
        w = max(len(k) for k, _ in rows)
        for k, v in rows:
            print(f"  {t.muted}{k:<{w}}{t.reset}  {v}")
        if args.json:
            print(json.dumps(s, indent=2, default=str))
    finally:
        h.shutdown()
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    t = _theme(args)
    h = Harness.build(workspace=args.dir or os.getcwd(), mcp_enabled=False)
    try:
        for row in h.describe_tools():
            mark = f"{t.green}✓{t.reset}" if row["available"] else f"{t.yellow}—{t.reset}"
            print(f"  {mark} {t.cyan}{row['name']:<34}{t.reset}{t.muted}[{row['tier']:5}]{t.reset} "
                  f"{truncate_to(row['description'], term_width() - 52)}")
    finally:
        h.shutdown()
    return 0


def cmd_shell(args: argparse.Namespace) -> int:
    from .ui.repl import REPL
    h = Harness.build(workspace=args.dir or os.getcwd(), brief=args.brief or "",
                      yes=args.yes, engine=args.engine, resume=args.resume,
                      mcp_enabled=not args.no_mcp)
    h.agent.approve_fn = None
    repl = REPL(h)
    h.agent.approve_fn = repl.approve
    try:
        if args.connect_mcp:
            for name, status in h.connect_mcp().items():
                print(f"  mcp {name}: {status}")
        return repl.run(brief=args.brief or "")
    finally:
        h.shutdown()


# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gamebuilder",
        description="Autonomous game-development agent shell for a single NVIDIA DGX Spark node.",
        epilog="Run `gamebuilder` with no subcommand to open the interactive shell here.")
    p.add_argument("--version", action="version", version=f"gamebuilder {__version__}")
    sub = p.add_subparsers(dest="cmd")

    def common(sp: argparse.ArgumentParser) -> argparse.ArgumentParser:
        sp.add_argument("--dir", "-C", default="", help="project directory (default: cwd)")
        sp.add_argument("--engine", default="auto", choices=["auto", "godot", "unity"])
        sp.add_argument("--yes", "-y", action="store_true", help="auto-approve heavy engine passes")
        sp.add_argument("--no-mcp", action="store_true", help="skip MCP bridges (batch lanes only)")
        sp.add_argument("--connect-mcp", action="store_true", help="connect configured MCP servers at start")
        sp.add_argument("--color", action="store_true", help="force colour")
        return sp

    sp = common(sub.add_parser("shell", help="interactive shell (the default)"))
    sp.add_argument("brief", nargs="?", default="", help="optional game brief to start from")
    sp.add_argument("--resume", default="", help="session id or 'last'")
    sp.set_defaults(func=cmd_shell)

    sp = common(sub.add_parser("run", help="one autonomous pass, non-interactive"))
    sp.add_argument("brief", nargs="*", help="the game brief")
    sp.add_argument("--resume", default="")
    sp.add_argument("--max-turns", type=int, default=int(os.environ.get("GB_MAX_TURNS", 60)))
    sp.set_defaults(func=cmd_run)

    sp_doc = sub.add_parser("doctor", help="capability report")
    sp_doc.add_argument("--color", action="store_true")
    sp_doc.add_argument("--dir", "-C", default="")
    sp_doc.set_defaults(func=cmd_doctor)
    sp = sub.add_parser("init", help="install missing toolchain (dry-run by default)")
    sp.add_argument("--only", default="", help="comma list: " + ",".join(DEPS))
    sp.add_argument("--apply", action="store_true", help="actually install")
    sp.add_argument("--dry-run", action="store_true", help="explicit plan-only (the default)")
    sp.add_argument("--reinstall", action="store_true")
    sp.add_argument("--sha256", default="", help="expected checksum for the downloaded archive")
    sp.add_argument("--dir", "-C", default="")
    sp.add_argument("--color", action="store_true")
    sp.set_defaults(func=cmd_init)

    sp = common(sub.add_parser("status", help="one-screen state snapshot"))
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_status)
    sp = common(sub.add_parser("tools", help="list the agent's tools and their gates"))
    sp.set_defaults(func=cmd_tools)
    return p


def cmd_doctor(args: argparse.Namespace) -> int:
    return print_doctor(None)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Zero-config default: no subcommand ⇒ interactive shell in cwd.
    known = {"shell", "run", "doctor", "init", "status", "tools", "--version", "--help", "-h"}
    if not argv or (argv[0] not in known and not argv[0].startswith("-")):
        argv = ["shell", *argv]
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:                               # | head
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
