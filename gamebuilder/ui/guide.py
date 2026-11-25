"""The operator's vocabulary and the guided flow — one table, two screens.

The product brief is "build it for gamers, build it like a developer from 2026". That is a request for
two vocabularies over one set of facts, and the failure it invites is a friendly skin: words that mean
nothing to someone who has never opened a terminal, a tick because a button was pressed, or a "nice"
view that quietly counts differently from the technical one. So this file owns:

* ``HUMAN`` — what each panel is called when the reader is a person, not a log parser;
* ``JARGON`` / ``PLAIN`` — the words the operator surface must not use, and what to say instead;
* ``JOURNEY`` — the steps from an idea to something played, each with the *one* command it runs and
  the artefact that proves it happened.

The terminal console and the browser panel both import these. Neither keeps a copy, and
``tests/test_ui_web.py`` says so: two tables is two truths.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: What each panel of the read model is called when the reader is a person rather than a log parser.
#: The keys are the real section names — `viewmodel.RunModel` owns those, and they never change — so
#: this is a caption table, not a second model.
HUMAN = {
    "status": "The project",
    "host": "The machine it runs on",
    "roadmap": "The plan",
    "gaps": "What still needs doing",
    "objective": "What it can do",
    "evidence": "What we actually know",
    "checkpoints": "Backups you can go back to",
    "steer": "Tell the team something",
    "team": "What it cost",
    "live": "Right now",
}

#: Developer words, and what the operator's screen says instead. The right column is the only place a
#: person who has not read the source meets these concepts, so it has to teach rather than paraphrase:
#: "the check that answers it" explains *oracle* in a way "oracle" does not.
PLAIN = {
    "oracle": "the check that answers it",
    "oracles": "the checks",
    "spine": "the ladder of “is it a game yet?”",
    "rung": "step on that ladder",
    "rungs": "steps on that ladder",
    "ledger": "what it actually saw",
    "ledgers": "what it actually saw",
    "ration": "what the box will afford",
    "claim": "something we do not know yet",
    "claims": "things we do not know yet",
    "broker": "the queue",
    "artefact": "the file it saved",
    "artefacts": "the files it saved",
    "gate": "a check",
    "gates": "the checks",
    "verify": "the check run",
    "precheck": "the quick check before the expensive one",
    "toolscope": "what that worker is allowed to touch",
    "jsonl": "log file",
    "sha256": "fingerprint",
    "psi": "time spent waiting",
    "MemAvailable": "free memory",
    "provenance": "where it came from",
}

#: Words that must never appear on the operator-facing surface. Not because they are secret — because
#: a first screen that uses them is a first screen that has to be explained, and this one may not
#: require an explanation. They stay in the developer fold, where they are the correct vocabulary.
JARGON = ("oracle", "spine", "rung", "ledger", "ration", "claim", "broker", "artefact", "gate",
          "verify", "precheck", "toolscope", "jsonl", "sha256", "psi", "memavailable")


@dataclass(frozen=True)
class Step:
    """One step of "how do I make a game with this", in the operator's words.

    `done` names a fact on disk, never a click. A wizard that marks a step complete because its button
    was pressed is a lie with a progress bar: the operator pressed it, the engine failed, and the
    screen still says ✓. Each of these is re-read from the same files the CLI reads on every poll.
    """

    ask: str                       # the question the screen asks, in plain language
    button: str                    # the label on the one button ("▶ Start building")
    run: tuple[str, ...] | None    # argv through cli.main, or None when it stays a typed command
    done: str                      # which measured fact marks this step finished
    hint: str = ""                 # what to type, shown in the box
    why: str = ""                  # one line on what happens if you press it
    manual: str = ""               # why there is no button (shown, not hidden)
    optional: bool = False


#: The flow a person can follow without knowing the words `factory`, `roadmap` or `acceptance`.
#: The first step whose fact is missing is the one the screen puts in front of them.
JOURNEY: tuple[Step, ...] = (
    Step("What do you want to build?",
         "Start building", ("new", "{idea}", "--dir", "{dir}"), "planned",
         hint="a newsroom sim where the story must ship before the deadline",
         why="the team plans your idea, then builds and checks the first thing you can actually do"),
    Step("How should it look?",
         "Set the look", ("art", "--dir", "{dir}", "--seed", "{idea}"), "look",
         hint="gritty 1970s newsroom, tungsten lamps, rain on the windows, 24 fps feel",
         why="everything the team makes is judged against this look, so it is worth one line now",
         optional=True),
    Step("Build the next bit",
         "Build the next bit", ("factory", "--dir", "{dir}", "--features", "1"), "built",
         why="designer → engineer → artist → QA → reviewer, and it only counts when the tests pass"),
    Step("See what you made",
         "", None, "seen",
         why="frames land below as the engine captures them",
         manual="the team captures these while it builds — nothing for you to press"),
    Step("Play it",
         "", None, "played",
         why="the team runs the game with fake presses and measures how it feels",
         manual="measured during the build; play it for real with your own keyboard"),
    Step("Put it online",
         "", None, "shipped",
         manual="pushing is deliberately yours to type: gamebuilder factory --push  ·  it is the one "
                "thing here that leaves the machine"),
)


class Refused(Exception):
    """A refusal with the reason in it — the browser gets the sentence, not a stack trace."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


def plain(text: object) -> str:
    """Developer words out of a sentence a person is handed; the facts underneath stay as they are.

    Applied by the *rendering* layers — the read model keeps the technical names, because the developer
    view, the CLI and the artefacts on disk all have to agree with the tools that write them.
    """
    import re

    out = str(text if text is not None else "")
    for word, human in PLAIN.items():
        out = re.sub(rf"\b{re.escape(word)}\b", human, out, flags=re.I)
    return out
