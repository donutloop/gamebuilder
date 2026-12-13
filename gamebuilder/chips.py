"""Verdict chips: one glanceable truth per tool call, each traceable to the artefact behind it.

The shell lane used to print `✓ godot_cli_test 3.4s GODOT TEST: PASS exit=0 wall=3.2s log=412l`
— which is the tool's own prose, at a width nobody can scan across twenty calls, and it reads the
same whether 12 tests passed or the suite quietly ran none. A chip says the *measured* thing:
`tests 12/12`, `validate ✓ 0 errors`, `frame 1152×648 UNREVIEWED`, `pushed a1b2c3d`.

Two rules, because a chip is a claim:

* **A number is printed only if it was read.** No tally in the output ⇒ `tests ?/0`, never a
  plausible 0/0 — an absent measurement is the thing an operator must see, not a pass.
* **The chip is derived from the tool's own result**, never from the model's summary of it. A chip
  is a summary and a summary is an excerpt, so the whole thing is one switch away:
  `--log-level debug` (or `GB_DEBUG=1`, which also un-clips every diagnostic in the run —
  `gamebuilder/util/diag.py`) puts the artefact path, the exit code and the log behind the claim
  into the run log, and `GB_DEBUG=1` prints them to the terminal as well.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .tools.base import CHIP_KEYS                                    # noqa: F401 - re-exported

_ERRORS = re.compile(r"errors?:\s*(\d+)", re.I)
_WARN = re.compile(r"warnings?:\s*(\d+)", re.I)
_EXIT = re.compile(r"exit=(-?\d+)")
_TALLY_PASSED = [re.compile(r"passed=(\d+)", re.I), re.compile(r"(\d+)\s+passed", re.I),
                 re.compile(r"passed[:\s=]+(\d+)", re.I)]
_TALLY_FAILED = [re.compile(r"failed=(\d+)", re.I), re.compile(r"(\d+)\s+failed", re.I),
                 re.compile(r"failed[:\s=]+(\d+)", re.I)]
_FPS = re.compile(r"\bfps[:=\s]+([0-9.]+)", re.I)

#: The tool calls that leave the project **different**. One definition, read by two lanes that must
#: never disagree: the supervisor's `run_made_change` (did this session repair anything?) and the
#: role's closing line (what did this session spend its calls on?).
#:
#: It lives here rather than in `core/factory.py` because of the import direction — `feed.py` renders
#: the closing line and may not import the factory — and a second copy in `feed.py` would be the
#: two-voices-one-fact bug this repo has been bitten by three times. `MUTATING_TOOLS` in
#: `core/factory.py` imports this one instead of restating it.
#:
#: Why the display needs to know: `✓ engineer 13t 21c 7m00s · fs_read×10 …` came out of a
#: six-distinct-tool cut taken in *first-seen order*, so a session whose first six tools were reads
#: hid its `fs_write` calls entirely. On the run that produced an empty game in eight hours, the one
#: line saying "the engineer wrote files" was cut for being seventh.
WRITE_TOOLS = frozenset({
    "fs_write", "fs_edit", "fs_mv", "fs_cp", "fs_delete", "fs_mkdir", "fs_touch",
    "docs_write", "docs_append", "docs_edit",
    "godot_cli_scene", "godot_cli_project_setting", "godot_cli_environment", "godot_cli_import",
    "godot_cli_new_project", "godot_cli_resource",
    "sculta_generate", "asset_vendor", "asset_download", "asset_library_vendor",
})


def _first(rx: list[re.Pattern], text: str) -> int | None:
    for r in rx:
        m = r.search(text or "")
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                return None
    return None


def _dims(data: dict[str, Any], head: str) -> tuple[int, int]:
    """Frame dimensions, read from the tool's data or from the PNG header — never guessed."""
    w, h = data.get("width"), data.get("height")
    if isinstance(w, int) and isinstance(h, int) and w and h:
        return w, h
    png = str(data.get("png") or data.get("frame") or "")
    if png:
        try:
            from .core.vision import image_dims
            p = Path(png)
            if p.is_file():
                got = image_dims(p.read_bytes())
                if got:
                    return got[0], got[1]
        except Exception:                                       # noqa: BLE001 - a chip may say "?"
            pass
    return 0, 0


def chip(name: str, ok: bool = True, kind: str = "", head: str = "",
         data: dict[str, Any] | None = None) -> str:
    """One chip, or "" when there is nothing measured to say. `name` is the tool name."""

    d = {k: v for (k, v) in (data or {}).items() if k in CHIP_KEYS}
    text = head or ""

    if name in ("godot_cli_validate", "godot_cli_lint"):
        n = _first([_ERRORS], text)
        short = {"godot_cli_lint": "lint"}.get(name, "validate")
        if n is None:
            return f"{short} {'✓' if ok else '✗'} ? errors"           # absence, not a zero
        return f"{short} {'✓' if n == 0 else '✗'} {n} errors"

    if name == "godot_cli_test":
        p, f = _first(_TALLY_PASSED, text), _first(_TALLY_FAILED, text)
        p = p if p is not None else int(d.get("tests_passed") or 0)
        f = f if f is not None else int(d.get("tests_failed") or 0)
        if p == 0 and f == 0 and "0 passed" not in text.lower():
            return "tests ?/0  (no tally — that is not green)"
        return f"tests {p}/{p + f} {'✓' if f == 0 and p > 0 else '✗'}"

    if name == "godot_cli_smoke":
        code = _first([_EXIT], text)
        return f"boot {'✓' if code == 0 else '✗'} exit={code if code is not None else '?'}"

    if name == "godot_cli_screenshot":
        w, h = _dims(d, text)
        shot = f"frame {w}×{h}" if w and h else "frame ?"
        png = str(d.get("png") or "")
        if png:
            try:
                from .core.vision import review_path
                shot += " reviewed" if review_path(png).is_file() else " UNREVIEWED"
            except Exception:                                   # noqa: BLE001 - cosmetic at worst
                pass
        return shot

    if name == "godot_cli_profile":
        fps = d.get("fps") if isinstance(d.get("fps"), (int, float)) else None
        if fps is None:
            m = _FPS.search(text)
            fps = float(m.group(1)) if m else None
        breach = d.get("breaches") or []
        return (f"fps {fps:.0f}" if isinstance(fps, float) else "fps ?") + \
            (f" ⚠{len(breach)} budget" if breach else "")

    if name in ("git_commit", "git_milestone"):
        sha = str(d.get("sha") or "")
        if d.get("noop"):
            return "commit · nothing to write"
        return f"committed {sha[:9]}" if sha else "committed ?"

    if name == "git_checkpoint":
        n = d.get("files")
        cid = str(d.get("checkpoint") or "")
        # The count is the useful part: "a checkpoint exists" is worthless if it silently captured
        # nothing, which is exactly what `git stash` does to untracked files.
        return f"checkpoint {cid} {n} files" if isinstance(n, int) else "checkpoint ?"

    if name == "git_rollback":
        if not ok:
            return f"rollback ✗ {kind or 'refused'}"
        return (f"restored {d.get('checkpoint') or '?'} "
                f"({d.get('restored', '?')} files, undo {d.get('undo') or '?'})")

    if name == "git_checkpoints":
        n, usable = d.get("count"), d.get("usable")
        if not isinstance(n, int):
            return "checkpoints ?"
        return f"checkpoints {usable}/{n}" + (" ⚠gc'd" if isinstance(usable, int) and usable < n else "")

    if name == "git_push":
        return f"pushed {str(d.get('sha') or d.get('pushed') or '')[:9] or '?'}" if ok \
            else f"push refused [{kind or 'refused'}]"

    if name == "vision_inspect":
        if not ok and kind in ("no-frame", "degenerate-frame", "not-an-image", "unavailable",
                               "outside-jail"):
            return f"vision ✗ {kind}"
        blank = bool(d.get("blank"))
        sev = str(d.get("severity") or ("blocking" if blank else "")).lower()
        return f"vision {'✗ ' + sev if sev in ('blocking', 'minor') else '✓ ok'}"

    if name in ("sculta_generate", "sculta_generate_many"):
        if name.endswith("_many"):
            ok, failed = d.get("ok"), d.get("failed")
            return f"meshes {ok}/{ok + failed}" if isinstance(ok, int) else "meshes ?"
        t = d.get("tris")
        return f"mesh {t} tris" if isinstance(t, int) else "mesh ?"

    # ---- the Godot reading lanes: free passes still get a line, or the feed looks idle
    # while the agent is actually auditing a whole project (rule 7: a running loop and a
    # wedged one may not look the same).
    if name == "godot_cli_audit":
        e, w = d.get("errors"), d.get("warnings")
        if not isinstance(e, int):
            return "audit ?"
        return f"audit {'✓' if e == 0 else '✗'} {e} errors" + (f" {w} warn" if w else "")

    if name == "godot_cli_inspect":
        t = str(d.get("target") or "?")
        n = d.get("nodes")
        if isinstance(n, int):
            return f"inspect {t} {n} nodes"
        for key in ("referenced_by", "actions", "scenes", "scripts", "counts"):
            if isinstance(d.get(key), (list, dict)):
                return f"inspect {t} {len(d[key])}"
        return f"inspect {t}"

    if name == "godot_cli_scene":
        op = str(d.get("op") or "?")
        n = d.get("nodes")
        if not ok:
            return f"scene {op} ✗"
        return f"scene {op} ✓" + (f" {n} nodes" if isinstance(n, int) else "")

    if name == "godot_cli_playtest":
        m = d.get("measured") if isinstance(d.get("measured"), dict) else {}
        failed = d.get("failed") or []
        unev = d.get("unevidenced") or []
        if not ok:
            tag = ", ".join([str(x) for x in (failed or unev)[:3]])
            tail = f" (+{len(unev)} unevidenced)" if failed and unev else ""
            return f"feel ✗ {tag}{tail}" if tag else f"feel ✗{tail}"
        bits = []
        if m.get("max_stall_ms") is not None:
            bits.append(f"{float(m['max_stall_ms']):.0f}ms freeze")
        if m.get("shake_peak") is not None:
            bits.append(f"shake {float(m['shake_peak']):.2f}")
        if d.get("unevidenced"):
            bits.append(f"{len(d['unevidenced'])} unevidenced")
        return "feel ✓ " + ", ".join(bits) if bits else "feel ✓"

    if name == "godot_cli_spec":
        s = d.get("summary") if isinstance(d.get("summary"), dict) else {}
        failed = [str(x) for x in (d.get("failed_rules") or []) if x]
        if not ok:
            shown = failed[:2]
            # Counted against the *summary*, not against the ids handed over: the chip shows two and
            # the summary knows there were five, and "two shown, nothing said about the rest" is the
            # silent truncation AGENTS.md rule 20 forbids.
            total = int(s.get("failed") or 0) or len(failed)
            tag = ", ".join(shown)
            tail = f" (+{total - len(shown)} more)" if total > len(shown) else ""
            un = int(s.get("unevidenced") or 0)
            return f"rules ✗ {tag}{tail}" + (f" · {un} unmeasured" if un else "") \
                if tag else f"rules ✗ {un or '?'} unmeasured"
        passed = s.get("passed", "?")
        engine = int(s.get("passed_engine") or 0)
        # Same rule as the causal chip: "all rules held" is two different facts depending on who
        # measured them, and the operator cannot tell them apart from the artefact. Said only when it
        # differs — a fully node-read run gets the plain word, not a fraction that reads as a warning.
        provenance = ("" if not isinstance(passed, int) or passed == 0 else
                      f" · {engine}/{passed} node-read" if engine < passed else " · node-read")
        return (f"rules ✓ {passed}/{s.get('total', '?')}" + provenance
                + (f" · {s['unevidenced']} unevidenced" if s.get("unevidenced") else ""))

    if name == "godot_cli_perturb":
        s = d.get("summary") if isinstance(d.get("summary"), dict) else {}
        refuted = [str(x) for x in (d.get("refuted_claims") or []) if x]
        if not ok:
            shown = refuted[:2]
            total = int(s.get("refuted") or 0) or len(refuted)
            tag = ", ".join(shown)
            tail = f" (+{total - len(shown)} more)" if total > len(shown) else ""
            untested = int(s.get("unevidenced") or 0) + int(s.get("inconclusive") or 0)
            return f"causal ✗ {tag}{tail}" + (f" · {untested} untested" if untested else "") \
                if tag else f"causal ? {untested or '?'} untested"
        held = s.get("held", "?")
        engine = int(s.get("held_engine") or 0)
        # "3/3 held" is two different facts depending on who measured the number, and the operator
        # cannot tell them apart without opening the artefact — so the chip says which it is. Only said
        # when something held, and only spelled out when the instrument did not do all of it: a run that
        # was fully node-measured needs no asterisk to look as good as one that was.
        provenance = ("" if not isinstance(held, int) or held == 0 else
                      f" · {engine}/{held} node-measured" if engine < (held if isinstance(held, int) else 0)
                      else " · node-measured")
        return (f"causal ✓ {held}/{s.get('total', '?')}" + provenance
                + (f" · {s['conflicted']} contradicted" if s.get("conflicted") else "")
                + (f" · {s['inconclusive']} untestable" if s.get("inconclusive") else "")
                + (f" · {s['unevidenced']} unreported" if s.get("unevidenced") else ""))

    if name == "godot_cli_environment":
        lights = d.get("lights")
        n = len(lights) if isinstance(lights, list) else None
        mis = d.get("mismatches") or []
        env = d.get("environment") or {}
        if not ok:
            if mis and not env:
                return f"light ✗ {len(mis)} mismatch" + ("" if len(mis) == 1 else "es")
            return "light ✗ unlit" if not env else "light ✗"
        names = env.get("tonemap_mode_names") or []
        idx = env.get("tonemap_mode")
        tone = names[idx] if isinstance(idx, int) and 0 <= idx < len(names) else ""
        bits = [b for b in [str(tone).lower() if tone else "",
                            "glow" if env.get("glow_enabled") else "",
                            "ssao" if env.get("ssao_enabled") else "",
                            f"{n} lights" if n else ""] if b]
        return "light ✓ " + ", ".join(bits) if bits else "light ✓"

    if name == "godot_cli_eval":
        if not ok:
            return f"eval ✗ {kind or 'failed'}"
        v = str(d.get("value") or "")
        return f"eval → {v[:28]}" if v else "eval → <no value>"

    if name == "godot_cli_project_setting":
        return "setting ✓" if ok else f"setting ✗ {kind or 'refused'}"

    if name == "assets_audit":
        if not d:
            return "assets ?  (nothing was measured — that is not a pass)"
        tris, mats, pbr = d.get("tris_total"), d.get("materials", 0), d.get("pbr_materials", 0)
        mp = d.get("texture_mp_total")
        if tris is None:
            return "assets ?  (no tally — that is not green)"
        out = f"assets {tris:,} tris · {mp} MP"
        out += f" · {pbr}/{mats} PBR" if mats else " · no materials"
        bad = d.get("breaches") or []
        return ("✓ " + out) if ok else (f"✗ {out} · {len(bad)} budget breach(es)")

    if name in ("art_bible", "art_status"):
        if not ok and kind in ("no-bible", "no-target"):
            return "look target ✗ none (visual gates closed)"
        if not ok:
            return f"look target ✗ {kind or 'unenforceable'}"
        fp = str(d.get("fingerprint") or d.get("fps_target") or "")
        return f"look target ✓ {fp[:12]}" if fp else "look target ✓"

    if name == "arch_status":
        # The count lives in the tool's own `data`, but chips only carry whitelisted keys, so this
        # says the one thing that never needs a number to be honest: was the contract readable.
        return "contract ✓" if ok else f"contract ✗ {kind or 'unreadable'}"

    if name == "arch_amend":
        return "amend ✓" if ok else f"amend ✗ {kind or 'refused'}"

    if name in ("adr_status", "adr_write"):
        # `decision ✓` for a record that landed, `register ✓` for a read that answered. The failure
        # names the register's own kind (`adr-invalid`, `missing`) so a red line here reads as "the
        # paper is wrong", not "the box is broken" — the distinction every refusal in this file draws.
        verb = "decision" if name == "adr_write" else "register"
        return f"{verb} ✓" if ok else f"{verb} ✗ {kind or 'refused'}"

    if name == "vision_inspect" and (d.get("polish") is not None or d.get("palette_ok") is not None):
        # the AAA dimensions ride on the same artefact as the blank/readable check
        bits = [("pal", d.get("palette_ok")), ("lit", d.get("lighting_ok")),
                ("read", d.get("readability_ok"))]
        flags = " ".join(f"{k}{'' if v else '✗'}" for k, v in bits if v is not None)
        return f"vision {d.get('polish')}/5 {flags}".strip()

    if name == "shell_run":
        # The exit code the tool *measured*, read from its own `data` first. The text fallback looks
        # for `exit=0`, and the shell lane writes `(exit 0, 0.0s)` — with no `=` — so in the live run
        # every one of the engineer's eleven commands rendered `exit=?`, green or red alike: the one
        # place an operator could see a non-zero shell exit was a column that could not say it. `?`
        # now means the honest thing — nobody measured it (timed out, or no code came back).
        code = d.get("exit")
        if code is None:
            code = _first([_EXIT], text)
        if code is None:
            return "exit=timeout" if d.get("timed_out") else "exit=?"
        return f"exit={code}"

    return ""


def chip_data(result: Any) -> dict[str, Any]:
    """Whitelisted slice of a `ToolResult.data` — safe to put on an event."""
    try:
        return result.chip_data() if hasattr(result, "chip_data") else {}
    except Exception:                                    # noqa: BLE001 - never break a turn
        return {}
