"""Shortening that is allowed to be wrong about nothing.

Why this exists (measured, not theoretical)
-------------------------------------------
A 26-hour unattended build produced 26 features, ~40M tokens and zero commits, and the answer sat
in the logs the whole time. Each engine pass printed a five-line verdict; the feed flattened it
with ``text[:110]`` — and a Godot verdict puts its *tally* first (``tests: total=3 passed=2
failed=1 RED``) and the line that actually names the broken thing further down::

    FAIL tests/test_boot.gd::test_scene_has_content: expected true: blockout food present

That line never reached the model, the terminal, or the journal, because one 110-character head
slice was feeding all three at once. The project was not broken for 26 hours; the *reporting* was,
and a head-only cut is the wrong shape for a diagnostic — machines report how they did first and
what went wrong last.

The rules in here
-----------------
* **Never cut the middle of a diagnosis.** :func:`clip` keeps the head *and* the tail.
* **A drop is announced, never hidden.** Every omission names how much went missing and, where a
  file holds the whole bytes, points at it. ``…`` is not an accounting: it asks the reader to
  guess whether anything was lost at all.
* **Lines beat characters.** :func:`summarize` spends a small budget on the lines that name a
  failure instead of the lines that merely opened the report.
* **An excerpt should name its own remedy.** ``note="read STATE.md yourself"`` turns "there is
  less here than you think" into "here is how to get the rest" — which is the difference between
  a truncated brief and a role that goes and reads the file.
* **Debugging outranks typography.** ``GB_DIAG=1`` (or ``GB_DEBUG=1``) lifts every budget in this
  module at once. One switch, and the box shows you everything.

This module renders; it decides nothing. No gate, ledger, scope or bar reads an excerpt to make a
call — the wall ``core/runlog.py`` holds, enforced by ``tests/test_diag_lane.py``.
"""
from __future__ import annotations

import logging
import os
import re
import sys

__all__ = ["clip", "summarize", "tail", "verbose", "is_clipped", "DEBUG_ENV",
          "configure_logging", "install_log_bridge",
          "LOG_LEVEL_ENV", "BRIDGE_LEVELS"]

#: The one switch. Named two ways because operators type both.
DEBUG_ENV = ("GB_DIAG", "GB_DEBUG")

#: Substrings that mean "this line is the one you wanted". What matters is that a line carrying
#: one of these survives a budget that would otherwise drop it.
_MARKERS = (
    "fail", "error", "expected", "assert", "traceback", "exception", "panic",
    "red", "✗", "cannot", "can't", "could not", "missing", "not found", "denied",
    "refus", "blocked", "breach", "stale", "unknown", "unevidenced", "hint",
    "invalid", "timeout", "crash", "leaked", "must",
)
_MARKER_RE = re.compile("|".join(re.escape(m) for m in _MARKERS), re.I)
_TALLY_RE = re.compile(r"(total=|exit=|wall=|log=|frames=|\d+ passed|\d+ failed)", re.I)
_LOCATION_RE = re.compile(r"[\w/.\-]+\.(gd|py|cs|tscn|tres|glb|png|jpg|json|cfg|godot)\b|::", re.I)
_MESSAGE_RE = re.compile(r":\s+\S{6,}")
_JOIN = " · "

#: What the accounting sentence roughly costs, reserved before any text is chosen, so a caller
#: asking for 70 characters is never handed 120 of them.
_MARKER_RESERVE = 44

_CLIP_MARK = re.compile(r"\[\+\d")


def verbose() -> bool:
    """True when an operator asked to see everything. Read per call, not at import: a test (or a
    shell) flips the environment and the next call obeys."""
    for name in DEBUG_ENV:
        raw = (os.environ.get(name) or "").strip().lower()
        if raw and raw not in ("0", "false", "no", "off"):
            return True
    return False


LOG_LEVEL_ENV = "GB_LOG_LEVEL"

_LEVELS = {"critical": logging.CRITICAL, "error": logging.ERROR, "warning": logging.WARNING,
           "info": logging.INFO, "debug": logging.DEBUG}


#: Is something else already painting this terminal? Set by `feed.attach()` / `feed.detach()`.
#: The stderr handler is a *fallback* voice: it exists for `gamebuilder --help`, for a crash before
#: the feed is built, and for a test process with no UI. Once the feed is live it must not write, or
#: the operator gets every warning twice — once formatted by the feed and once raw, in the middle of
#: whatever they were typing.
_UI_DEPTH = 0


def ui_listening(delta: int | None = None) -> bool:
    """Is a UI owning the terminal right now? Counted, not booleaned.

    A feed that attaches and detaches inside another feed (a nested run, a test that builds two) must
    not silence the fallback handler while the outer one is still painting, so each attach takes the
    reference and each detach drops it. The **sign** is the instruction — positive (or `True`) takes
    one, negative (`False`, or any value ≤ 0) releases one — and the count never goes below zero, so a
    stray detach cannot leave the terminal permanently silent. Read the sign, not the truthiness:
    `ui_listening(-1)` used to *increment* (a truthy delta meant attach), and a caller that released
    in a `while ui_listening()` loop therefore spun the counter up forever and hung the run — which is
    the exact shape this counter exists to keep honest.
    """
    global _UI_DEPTH
    if delta is not None:
        _UI_DEPTH = max(0, _UI_DEPTH + (1 if delta > 0 else -1))
    return _UI_DEPTH > 0


def ui_voice_filter(record: logging.LogRecord) -> bool:
    """Filter: drop the record for the stderr handler while the feed is the one voice."""
    return not ui_listening()


def configure_logging(*, force_level: str = "") -> int:
    """Make the package's own diagnostics reachable, which until now they were not.

    Every module here calls ``log.debug("why we dropped it", exc_info=True)`` and nothing in the
    project ever installed a handler, so Python's last-resort handler printed WARNING and above to
    stderr and threw the rest away — including every explanation of *why* a ledger stayed empty, a
    journal skipped a row or a clip dropped a diagnosis. That is the difference between a box you
    can debug and a box you can only restart.

    Policy, in one place so the switch is one switch:

    * ``GB_LOG_LEVEL=debug|info|warning|…`` picks the level explicitly;
    * ``GB_DIAG=1`` / ``GB_DEBUG=1`` (the same switch that lifts every clip budget) implies
      ``debug`` — asking to see everything means asking to see the lines below the fold;
    * otherwise ``warning``: an unattended run's terminal belongs to the feed, and a logger that
      chats over the one volatile line is the failure this project already documents twice.

    Idempotent and never raises: it is called from ``cli.main`` and from tests, and a logging setup
    that can crash the CLI is a worse bug than the one it fixes. Returns the level installed.
    """
    root = logging.getLogger("gamebuilder")
    wanted = (force_level or os.environ.get(LOG_LEVEL_ENV, "") or "").strip().lower()
    if wanted not in _LEVELS:
        wanted = "debug" if verbose() else "warning"
    level = _LEVELS[wanted]
    try:
        bridged = any(getattr(h, "_gb_bridge", False) for h in root.handlers)
        mine = [h for h in root.handlers if getattr(h, "_gb_handler", False)]
        if not mine:
            handler = logging.StreamHandler(sys.stderr)
            handler.setFormatter(logging.Formatter("%(levelname).1s %(name)s: %(message)s"))
            handler._gb_handler = True       # noqa: SLF001 - ours, so the setup stays idempotent
            # While a UI is listening this handler writes nothing at all. `feed.attach()` owns the
            # screen — it stamps, aligns, clears the volatile line and repaints the prompt — and a
            # second writer to the same descriptor is how the live run printed
            # `! planner item refused: …` and, one line below it over the half-painted `steer› `
            # prompt, `W gamebuilder.autopilot: planner item refused: …`. One fact, one voice, and
            # the one that knows how to paint wins. The run log still gets the full bytes.
            handler.addFilter(ui_voice_filter)
            root.addHandler(handler)
            mine = [handler]
        # The *handler* decides the terminal's volume, and it has to be re-set on every call: an
        # idempotency guard that only ever applies the first level makes a later
        # `--log-level debug` (or a GB_DEBUG read at import) silently do nothing — verified, and the
        # reason this line is not simply inside the `if` above.
        for handler in mine:
            handler.setLevel(level)
        # The logger has to be at least as loud as the loudest thing listening to it, or records are
        # dropped before any handler sees them — which is how a bridge to the run log quietly
        # collected nothing. The terminal stays at `level` because its handler says so.
        root.setLevel(logging.DEBUG if bridged else level)
        root.propagate = False                                  # no double print through the root
    except Exception:                                           # noqa: BLE001 - never the CLI's problem
        return 0
    root.log(logging.DEBUG, "logging at %s (GB_LOG_LEVEL=%s, diagnostics=%s)",
             wanted, os.environ.get(LOG_LEVEL_ENV, ""), "everything" if verbose() else "clipped")
    return level


#: Which logger records the file plane may carry. Deliberately *below* warning: the feed already
#: owns the red line, `client.py` already logs a retry only when no UI is listening, and a second
#: voice for the same fact is the failure this project documents twice. What no plane owns is the
#: swallowed reason — `log.debug("live journal dropped an update", exc_info=True)` — which is
#: exactly what a person wants at 04:00 and what Python's last-resort handler throws away.
BRIDGE_LEVELS = (logging.DEBUG, logging.INFO)


def install_log_bridge(runlog: object, *, levels: tuple[int, ...] = BRIDGE_LEVELS,
                       logger: str = "gamebuilder") -> int:
    """Route the package's own low-level records into the run log, traceback and all.

    Every module here explains itself with ``log.debug(...)``; until now nothing collected those
    lines, so "why did the ledger stay empty" had no answer after the run. This installs a handler
    that turns each record into one run-log row (`level` derived by the log's own policy, the
    exception rendered in full) and never raises: a logging bridge that can break a build is worse
    than the silence it replaces. Returns the number of levels wired (0 = nothing installed).
    """
    if runlog is None:
        return 0
    root = logging.getLogger(logger)
    # Guarded per run log, not per process: a resumed run, or a test, opens a second RunLog in the
    # same interpreter, and a bridge that only ever installs once would quietly keep writing the
    # first one's file — the "the log quietly stops" failure this project has been bitten by twice.
    if any(getattr(h, "_gb_bridge", False) and getattr(h, "_gb_target", None) is runlog
           for h in root.handlers):
        return 0
    wanted = tuple(levels)

    class _Bridge(logging.Handler):
        _gb_bridge = True
        _gb_target = runlog

        def emit(self, record: logging.LogRecord) -> None:      # noqa: ANN401 - logging's contract
            if record.levelno not in wanted:
                return
            try:
                text = record.getMessage()
                if record.exc_info:
                    # splitlines, not iteration over the formatted string: iterating a str hands
                    # you characters, and the traceback arrived as `T ⏎ r ⏎ a ⏎ c ⏎ e ⏎ …` — a
                    # traceback that reads as alphabet soup is exactly as useful as none.
                    lines = [ln for ln in logging.Formatter().formatException(
                        record.exc_info).splitlines() if ln.strip()]
                    text += "  |  " + " ⏎ ".join(lines)
                # The event *name* is where the line came from (`log.autopilot`, `log.godot_cli`),
                # not the literal "log": the closing block quotes the first record the floor hid, and
                # the live run therefore printed `the first was \`log\`` — six hidden explanations,
                # named by the verb that wrote them. Identity in the name, content in `text`.
                short = str(record.name or "").rsplit(".", 1)[-1] or "log"
                runlog.event(f"log.{short}",
                             level=logging.getLevelName(record.levelno).lower(),
                             text=f"{record.name}: {text}",
                             extra={"module": record.module, "line": record.lineno})
            except Exception:                                       # noqa: BLE001 - a log is not a fault
                pass

    try:
        root.addHandler(_Bridge())
        floor = min(wanted)                     # the logger must let the quietest record through
        if root.level == logging.NOTSET or root.level > floor:
            root.setLevel(floor)
    except Exception:                                           # noqa: BLE001 - a log is not a fault
        return 0
    return len(wanted)


def is_clipped(text: str) -> bool:
    """Did this string pass through us and lose bytes on the way? Anyone handed a sentence can
    ask, and a caller that promised "the whole verdict" can be checked."""
    return bool(_CLIP_MARK.search(text or ""))


def _omitted(chars: int, lines: int, full: str = "", *, tight: bool = False,
             note: str = "") -> str:
    """The accounting suffix. Deliberately awkward: it should read as a loss, not as decoration,
    and it names a number rather than an ellipsis. ``tight`` is the same sentence in a smaller
    dialect, for budgets that cannot hold both it and any text."""
    unit = ("chars", "lines") if not tight else ("c", "l")
    bits = []
    if chars:
        bits.append(f"{chars:,} {unit[0]}")
    if lines > 1:                       # "1 lines" is noise; one dropped line says nothing extra
        bits.append(f"{lines:,} {unit[1]}")
    body = " [+{0} dropped".format(", ".join(bits) or "content")
    if full and not tight:
        body += f" — full bytes: {full}"
    if note and not tight:
        body += f" — {note}"           # the remedy, in the same bracket: "read it yourself"
    return body + "]"


def _soft_cut(text: str, budget: int) -> str:
    """Like ``[:budget]``, but the cut walks back to a space when one is nearby, so an excerpt
    ends on a word instead of ``test_scene_ha``."""
    if len(text) <= budget:
        return text
    cut = text[:budget]
    space = cut.rfind(" ")
    return cut[:space] if space >= budget // 2 else cut


def clip(text: str, limit: int, *, full: str = "", note: str = "") -> str:
    """Head + tail, with an explicit accounting of what is missing.

    ``text[:limit]`` is fine for prose and wrong for logs: a traceback's last line is the
    exception and a test report's last line is the tally, so we keep both ends and put the gap in
    words. ``full`` names a file holding the uncut bytes (turns "I can't see it" into "there it
    is"); ``note`` names the action that gets the rest.

    ``limit`` is honoured down to about :data:`_MARKER_RESERVE` characters. Below that the
    accounting is compressed rather than cut, because an excerpt that hides that it is one is a
    lie rather than a preview. Callers that need a hard screen width truncate again on their side
    (`feed.truncate_to`) — display may ellipsize, a record may not.
    """
    text = "" if text is None else str(text)
    limit = int(limit or 0)
    if not text or limit <= 0 or len(text) <= limit or verbose():
        return text
    total_lines = text.count("\n") + 1
    for tight in (False, True):
        marker = _omitted(len(text), total_lines, full, tight=tight, note=note)
        room = limit - len(marker) - len(_JOIN)
        if room < 12:
            continue                    # no room for text in this dialect; try the smaller one
        # Head-weighted: in a diagnostic sentence the subject comes first
        # (`tests/test_boot.gd::test_scene_has_content:`) and the complement last, and the
        # multi-line case is handled line-by-line by summarize() anyway.
        head_budget = max(1, (room * 2) // 3)
        tail_budget = room - head_budget
        for _ in range(6):              # the real counts differ from the totals; shrink to fit
            head = _soft_cut(text, head_budget).rstrip()
            tail = text[-tail_budget:].lstrip()
            if " " in tail[:24] and tail_budget > 12:
                tail = tail[tail.index(" "):].lstrip()   # start on a word, not mid-token
            kept = len(head) + len(tail)
            body = (f"{head}{_JOIN}{tail}"
                    + _omitted(len(text) - kept,
                               total_lines - head.count("\n") - tail.count("\n") - 1,
                               full, tight=tight, note=note))
            if len(body) <= limit:
                return body
            tail_budget = max(4, tail_budget - max(8, tail_budget // 3))
            if tail_budget <= 4:
                break
    # Nothing fit but the admission. That is still the truth, and it is never truncated.
    return _omitted(len(text), total_lines, full, tight=(limit < _MARKER_RESERVE), note=note)


def tail(text: str, limit: int, *, full: str = "", note: str = "") -> str:
    """The last ``limit`` characters, with the front named as the thing that went missing.

    For the cases where the end genuinely is the information — a log's final lines, the summary a
    tool prints last — and the head may go. It still says how much of the head went, because "…"
    alone asks the reader to guess whether anything was lost.
    """
    text = "" if text is None else str(text)
    limit = int(limit or 0)
    if not text or limit <= 0 or len(text) <= limit or verbose():
        return text
    marker = _omitted(len(text) - min(len(text), limit), text.count("\n") + 1, full, note=note)
    room = limit - len(marker)
    if room < 12:
        return marker
    kept = text[-room:]
    if " " in kept[:24]:
        kept = kept[kept.index(" "):].lstrip()
    return kept + marker


def score(line: str, index: int, total: int) -> int:
    """How much this line is worth when the budget only fits a sentence.

    A report's first line is usually a scoreboard (``GODOT TEST: FAIL exit=1 wall=0.2s log=9l``):
    it says *how* it went and never *what* went wrong, so it is discounted even though it matches
    the failure vocabulary. What we want is the line with a place and a message in it.
    """
    s = 0
    if _MARKER_RE.search(line):
        s += 3
    if _LOCATION_RE.search(line):
        s += 3                                   # a file, a line number, a test path
    if _MESSAGE_RE.search(line):
        s += 1                                   # `thing: a message`, not `thing: 3`
    if _TALLY_RE.search(line):
        s -= 2                                   # scoreboard noise
    if index == 0:
        s -= 1
    if index == total - 1:
        s += 1                                   # machines save the verdict for last
    return s


def summarize(text: str, limit: int, *, full: str = "", sep: str = _JOIN,
              note: str = "") -> str:
    """One line, ``limit`` characters, spent on the lines that name a failure.

    Order of honour: the most informative marked lines (a file plus a message beats a scoreboard),
    then whatever budget is left for the lines that merely set the scene — filled in the order the
    tool printed them, so the excerpt reads top-to-bottom. Everything dropped is counted, and
    ``full``/``note`` say where the rest lives.
    """
    text = "" if text is None else str(text)
    if not text or limit <= 0 or len(text) <= limit or verbose():
        return text
    raw = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(raw) <= 1:
        return clip(raw[0] if raw else text, limit, full=full, note=note)

    def one(line: str) -> str:
        return " ".join(line.split())             # the feed prints one line per act

    one_lines = [one(ln) for ln in raw]
    scored = sorted(((score(ln, i, len(raw)) if _MARKER_RE.search(ln) else -1, i, ln)
                     for i, ln in enumerate(one_lines)), key=lambda t: (-t[0], t[1]))
    if not any(s >= 0 for s, _, _ in scored):
        # nothing matched, so spend the budget front-to-back rather than pretending taste
        return clip(text, limit, full=full, note=note)

    reserve = 24                        # room for the accounting, or the sentence lies about itself
    kept: list[str] = []
    used = 0
    for sc, _, ln in scored:             # most informative first
        if sc < 0:
            continue
        cost = len(ln) + (len(sep) if kept else 0)
        if used + cost > max(0, limit - reserve):
            continue                     # not "break": a short, damning line may still fit later
        kept.append(ln)
        used += cost
    top = scored[0][2]
    if top not in kept:
        # The best line did not fit, so a summary of the cheap lines around it would be a
        # scoreboard wearing a diagnosis's clothes. Show the best line, clipped, and say so.
        return clip(top, limit, full=full, note=note)
    if not kept:
        return clip(one_lines[0], limit, full=full, note=note)

    for ln in one_lines:                 # context fills whatever is left, in printed order
        if ln in kept:
            continue
        cost = len(ln) + len(sep)
        if used + cost > max(0, limit - reserve):
            continue
        kept.append(ln)
        used += cost
    kept.sort(key=one_lines.index)       # read top-to-bottom, the way the tool wrote it
    body = sep.join(kept)
    dropped_lines = len(raw) - len(kept)
    dropped_chars = max(0, sum(len(l) for l in one_lines) - sum(len(l) for l in kept))
    if dropped_lines <= 0 and dropped_chars <= 0:
        return body
    return body + _omitted(dropped_chars, dropped_lines, full, note=note)
