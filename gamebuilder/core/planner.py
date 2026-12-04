"""Feature planner: turn a seed idea into session-sized work items.

The autopilot must never run out of ideas *and* must never invent work it cannot verify. So the
planner is a narrow, structured request — not a chat about game design:

* **Strict json_schema**, not prose scraped with a regex. The endpoint is verified to honour
  `response_format` strict mode, so a plan either parses as data or it did not happen.
* **Done work is subtracted.** The prompt carries the titles already on the ledger, so the model
  plans the frontier instead of re-pitching milestone 1 for the ninth time.
* **Every item must name the command that decides it.** "Make it look better" is not a feature;
  "`godot_cli_validate` green + a frame where the player is visibly lit" is.
* **The queue is not the installer.** A model asked for features will happily queue "Install Godot
  templates" — and on the live `snake_03122026` run that item was priority 1, so the loop spent its
  first feature (277 s, 14 turns, 232k tokens, eleven `shell_run` calls, two guard refusals, one
  `curl` of a 100 MB `.tpz` with no checksum and no magic-byte check) building the *toolchain*
  instead of the game. `refuse_unverifiable` is the policy that keeps that work out of the agent
  queue and names the door that owns it (`make install`), which is where downloads get SHA256,
  magic bytes and an ELF `e_machine` check — the discipline `toolchain.py` exists to enforce.
* **It fails closed.** Bad JSON, an empty plan, a dead endpoint: returns `[]` and the caller falls
  back to the deterministic backlog. An unusable planner is a speed bump, not an outage.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from .architecture import VERIFY_COMMANDS

log = logging.getLogger("gamebuilder.planner")

MAX_ITEMS = 10

PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "features": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                    "acceptance": {"type": "string"},
                    "verify": {"type": "string"},
                    "priority": {"type": "integer"},
                },
                "required": ["title", "detail", "acceptance", "verify", "priority"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["features"],
    "additionalProperties": False,
}

SYSTEM = (
    "You are the producer for a solo autonomous game build on one NVIDIA GB10 node. Output ONLY "
    "JSON matching the schema, with no prose before or after it. Each feature must be: (1) "
    "completable by one agent session of ~40 tool calls, (2) vertically playable or visibly "
    "observable — not 'refactor', not 'infrastructure', (3) decided by one named headless command, "
    "e.g. godot_cli_validate, godot_cli_test, godot_cli_screenshot, blender export, or a listed "
    "project test. Order matters: lowest priority number is built first, and the build must be "
    "playable after every single feature. Keep strings short: title <= 8 words, detail <= 25 words, "
    "acceptance <= 20 words, verify <= 6 words. Never plan a feature already on the ledger, and "
    "never plan something requiring an interactive editor, a GUI, a container, or a download."
)


def _salvage_array(blob: str) -> Any:
    """Recover the complete items from a truncated array.

    A local model at `max_tokens` stops mid-string: `{...}, {"title": "Play"` — and discarding
    the whole plan there means the autopilot silently builds the canned fallback list while the
    exit code says success. So: walk the text tracking string/brace state, keep everything up to
    the last *complete* top-level object, close the array, and take what survived.
    """
    start = blob.find("[")
    if start < 0:
        return None
    body = blob[start:]
    depth = 0
    instr = esc = False
    last_close = -1
    for i, ch in enumerate(body):
        if instr:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                instr = False
            continue
        if ch == '"':
            instr = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                last_close = i
            elif depth < 0:
                break
    if last_close < 0:
        return None
    try:
        return json.loads(body[:last_close + 1] + "]")
    except json.JSONDecodeError:
        return None


def _extract_json(text: str) -> Any:
    """Parse model output that may be fenced, prefixed, trailed by prose, or truncated."""
    if not text:
        return None
    blob = text.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", blob, re.S)
    if fence:
        blob = fence.group(1).strip()
    try:
        return json.loads(blob)
    except json.JSONDecodeError:
        pass
    start, end = blob.find("{"), blob.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(blob[start:end + 1])
        except json.JSONDecodeError:
            pass
    salvaged = _salvage_array(blob)
    if salvaged is not None:
        log.info("planner JSON was truncated; salvaged the complete items")
        return {"features": salvaged}
    return None


def plan_features(client, seed: str, done_titles: list[str] | None = None,
                  open_titles: list[str] | None = None, caps_note: str = "",
                  engine: str = "godot", max_items: int = MAX_ITEMS) -> list[dict[str, Any]]:
    """Ask for the next features. Returns [] on any failure — the caller decides the fallback."""
    done_titles, open_titles = done_titles or [], open_titles or []
    user = [f"Game seed:\n{seed[:1200]}", ""]
    if done_titles:
        user.append("Already built and committed (do not re-plan these): "
                    + "; ".join(done_titles[:40]))
    if open_titles:
        user.append("Already queued (do not duplicate): " + "; ".join(open_titles[:40]))
    if caps_note:
        user.append(f"Host/toolchain reality: {caps_note}")
    user.append(f"Engine: {engine}, headless only.")
    user.append(f"Return at most {max_items} features. If the game is complete, return an empty list.")
    prompt = "\n".join(user)

    try:
        res = client.complete(prompt, system=SYSTEM, thinking=False, max_tokens=2000,
                              extra={"response_format": {
                                  "type": "json_schema",
                                  "json_schema": {"name": "feature_plan",
                                                  "schema": PLAN_SCHEMA, "strict": True}}})
        raw = res.text if hasattr(res, "text") else str(res)
    except (TypeError, AttributeError) as exc:
        # A wrong signature is a broken lane, not a bad plan. Swallowing this (which is how
        # this bug first presented: every plan came back empty and every exit code said 0)
        # would let the autopilot run for hours on a planner that never worked.
        raise RuntimeError(f"planner cannot call the client: {exc}") from exc
    except Exception as exc:                                # noqa: BLE001 - transport/endpoint faults
        log.warning("planner request failed: %s", exc)
        return []

    data = _extract_json(raw)
    if isinstance(data, dict):
        items = data.get("features")
    elif isinstance(data, list):
        items = data
    else:
        log.warning("planner returned unparseable output: %r", (raw or "")[:160])
        return []
    if not isinstance(items, list):
        return []

    out: list[dict[str, Any]] = []
    for it in items[:max_items]:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip().replace("\n", " ")[:180]
        if not title:
            continue
        try:
            priority = int(it.get("priority") or 100)
        except (TypeError, ValueError):
            priority = 100
        out.append({"title": title,
                    "detail": str(it.get("detail") or "").strip()[:600],
                    "acceptance": str(it.get("acceptance") or "").strip()[:300],
                    "verify": str(it.get("verify") or "").strip()[:120],
                    "priority": max(1, min(priority, 999))})
    return out


#: Words that mean "this item is the installer's job, not a session's". The check is on the
#: title+detail text because these items are the model's own prose, and every one of them describes
#: work whose artifacts live *outside* the project: an engine binary, an export-template catalogue,
#: a Blender package, a driver. `toolchain.py` installs those with a checksum, a magic-byte check and
#: an arch check; a role session with `shell_run` has none of that, and the evidence gate cannot
#: re-measure a download it was never given a receipt for.
TOOLCHAIN_WORK = (
    "export template", "export_templates", ".tpz", "install godot", "download godot",
    "install godot engine", "godot binary", "install blender", "download blender",
    "install the engine", "install engine", "install driver", "install sdk", "download sdk",
    "install export", "setup export", "apt install", "pip install", "install make",
    "install vulkan", "install nvidia", "install mesa",
)

#: The installer's own door, imported rather than restated: a hint must name a command that exists
#: (AGENTS: "any new hint naming a command must name one `cli.main()` actually accepts").
_INSTALL_DOOR = ""
try:                                            # pragma: no cover - the constant is module-level
    from ..toolchain import INSTALL_DOOR as _INSTALL_DOOR
except Exception:                               # noqa: BLE001 - a hint, not a dependency
    _INSTALL_DOOR = ""


#: What a `verify:` may name for a queued feature to be staffable at all: the commands that decide
#: something, imported from the architecture lane's table rather than restated, plus the three
#: measured-report tools a feature is legitimately gated on (a frame the vision lane has looked at,
#: an audit the scan can reproduce, the build's own API table). Parity with the shipped registry is
#: asserted in `tests/test_autopilot.py`, the same discipline `VERIFY_COMMANDS` and `HARNESS_ARGS`
#: obey — a hint or a verify naming a tool that does not exist is an instruction nobody can follow.
INSTRUMENTS = frozenset(VERIFY_COMMANDS | {
    "godot_cli_screenshot", "godot_cli_status", "godot_cli_api", "vision_inspect",
    "assets_audit", "arch_status", "adr_status",
})


def instrument_names() -> frozenset[str]:
    """The vocabulary a feature's `verify:` is checked against (one place, for the lane and its test)."""
    return INSTRUMENTS


def _looks_like_installer_work(text: str) -> str:
    low = " ".join(str(text or "").lower().split())
    for needle in TOOLCHAIN_WORK:
        if needle in low:
            return needle
    return ""


def refuse_unverifiable(items: list[dict[str, Any]], *,
                        instruments: set[str] | frozenset[str] | None = None
                        ) -> tuple[list[dict[str, Any]], list[str]]:
    """Split a proposed plan into what the loop may staff and what it must refuse. `(kept, refusals)`.

    Two refusals, both aimed at a bug the live run showed paying for itself:

    1. **toolchain work is the installer's.** See `TOOLCHAIN_WORK` — an item that downloads an engine
       component is dropped, with the door named, rather than run as a session.
    2. **an item with no instrument is not an item.** `verify` must name a shipped tool or a
       `tests/*.gd` file. The planner's own promise is "every item names the command that decides
       it"; until now nothing checked it, so `verify: godot_cli_validate` against the criterion
       "Godot templates installed successfully" — a command that cannot possibly decide that — was
       queued, run, and could only ever end unverified.

    The refusals are returned, not swallowed: a dropped item that is not *said* is the same failure
    as an empty ledger, and `core/generate.py` already refuses on this rule for the same reason.
    """
    names = set(instruments if instruments is not None else INSTRUMENTS)
    kept: list[dict[str, Any]] = []
    refusals: list[str] = []
    for it in items:
        title = str((it or {}).get("title") or "").strip()
        text = f"{title} {(it or {}).get('detail') or ''}"
        needle = _looks_like_installer_work(text)
        if needle:
            door = _INSTALL_DOOR or "make install"
            refusals.append(
                f"{title!r} is toolchain work (it says {needle!r}): the loop does not install "
                f"engine components in a role session — that is `{door}`'s job, which verifies "
                "SHA256, magic bytes and the ELF machine before executing anything. Queue the "
                "feature that needs the component, not the download.")
            continue
        verify = str((it or {}).get("verify") or "").strip()
        head = verify.split("(")[0].split()[0].strip("`",).strip(",") if verify else ""
        head = head.rstrip(":")
        if not verify or not (head in names or verify.startswith("tests/")
                              or verify.startswith("res://tests/")
                              or head.startswith("godot ") or head.startswith("make ")):
            refusals.append(
                f"{title!r} names no instrument that can decide it (verify: {verify!r}). Name a "
                "shipped tool (`godot_cli_test`, `godot_cli_validate`, `godot_cli_screenshot`, "
                "`assets_audit`, …) or a `tests/test_*.gd` file, or the item is a wish — and a wish "
                "buys sessions that can only end unverified.")
            continue
        kept.append(it)
    return kept, refusals


def caps_note_for(caps) -> str:
    """Tell the planner what the box can actually do, so it does not plan a mocap pass on a
    node with no Blender."""
    try:
        rows = caps.refresh().all()
    except Exception:                                       # noqa: BLE001
        return ""
    have = [r.name for r in rows if r.present]
    miss = [r.name for r in rows if not r.present]
    return ("available: " + (", ".join(have) or "nothing") + "; missing: "
            + (", ".join(miss) or "nothing") + ". Features must not depend on a missing toolchain "
            "unless the feature IS installing that toolchain.")
