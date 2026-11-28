"""Acceptance criteria as data the model must answer for (M-STRUCTURED).

The planner already emits acceptance criteria (`roadmap.json` → `Feature.acceptance`), and the
factory prints them into the engineer's brief. Until now that was the end of their life: nothing
checked the finished feature against them, so "done" meant "the tests the engineer chose to write
went green". A criterion nobody evaluated is not a criterion that passed.

This lane turns each criterion back into data — strict `response_format` json_schema, the same
mechanism the planner, the reviewer and the vision critique already use — and refuses a commit when
the answer says the feature is not done:

    {"criteria":[{"text":"player can jump","met":true,"evidence":"…"},
                 {"text":"head-up jump counter","met":false,"evidence":""}],
     "defects":[{"summary":"counter never repaints","severity":"blocking","repro":"…"}],
     "summary":"…"}

Three rules keep it honest:

* **Absence is a breach, never a pass.** If the ledger lists criteria and no report exists for
  *those* criteria, the gate says so. A dead endpoint produces no verdict — it does not produce
  "looks done".
* **A `met: true` with no evidence is not met.** The evidence string must name what was observed
  (a test name, a frame, a log line); an unevidenced tick is reported as unevaluated.
* **The report is bound to the criteria it answered.** The file records the sha256 of the exact
  criterion list; when the ledger text changes, the old report is stale rather than convenient.

Like the vision lane, this one judges. It never edits, never commits, and its refusal is only ever
as strong as what it actually read.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("gamebuilder.acceptance")

#: where the reports live, beside the rest of the loop's machine-captured truth
ACCEPTANCE_DIR = ".gamebuilder/acceptance"
SEVERITIES = ("none", "minor", "major", "blocking")
#: severities that stop a commit outright. `major` is included deliberately: on a one-node build
#: loop, "the shield upgrade only half-works" is not something to file and forget.
BLOCKING_SEVERITIES = ("blocking", "major")

CRITERIA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "criteria": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "met": {"type": "boolean"},
                    "evidence": {"type": "string"},
                },
                "required": ["text", "met", "evidence"],
                "additionalProperties": False,
            },
        },
        "defects": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "repro": {"type": "string"},
                },
                "required": ["summary", "severity", "repro"],
                "additionalProperties": False,
            },
        },
        "summary": {"type": "string"},
    },
    "required": ["criteria", "defects", "summary"],
    "additionalProperties": False,
}

SYSTEM = (
    "You are the QA lead for a solo autonomous game build. You did not write this feature and you "
    "get no credit for it shipping. Judge each acceptance criterion against the evidence supplied "
    "(the engine's own verify output, the diff, the frame review if any) and nothing else. A "
    "criterion is `met` only if you can point at the evidence that proves it — put that evidence in "
    "the `evidence` field (a test name, a log line, a file:line, an observed value). Anything you "
    "could not check gets `met: false` with an empty `evidence`, and a real problem gets a defect "
    "with the severity it deserves: `blocking` means the game is not playable or the criterion is "
    "plainly unmet, `major` means it half-works, `minor` is polish. Never infer success from the "
    "fact that tests exist. Answer only with JSON matching the schema."
)

_SPLIT = re.compile(r"\s*(?:\n|;|\u2014|(?<=[^\d])\s-\s)\s*")


def criteria_from(feature: Any) -> list[str]:
    """The ledger feature's acceptance criteria, one per line, as the gate will require them.

    The planner writes one string ("player can jump; coins increment the score"), so split on the
    separators it actually uses. Empty text means *no criteria were agreed*, which is not the same
    thing as zero criteria passing — the caller treats it as "nothing to gate on".
    """
    raw = str(getattr(feature, "acceptance", "") or "").strip()
    if not raw or raw.lower() in ("see gdd", "n/a", "-"):
        return []
    out: list[str] = []
    for part in _SPLIT.split(raw):
        p = " ".join(part.split()).strip(" .-\u2013\u2014")
        if len(p) >= 3 and p not in out:
            out.append(p[:200])
    return out


def fingerprint(criteria: list[str]) -> str:
    """Identity of a criterion list — a review is only valid for exactly these words."""
    blob = "\n".join(c.strip().lower() for c in criteria)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


@dataclass
class Criterion:
    text: str
    met: bool = False
    evidence: str = ""

    @property
    def credited(self) -> bool:
        """`met: true` with nothing to point at is the model agreeing with itself. Not credited."""
        return bool(self.met and " ".join(self.evidence.split()))


@dataclass
class Defect:
    summary: str
    severity: str = "minor"
    repro: str = ""

    @property
    def blocking(self) -> bool:
        return self.severity in BLOCKING_SEVERITIES


@dataclass
class Report:
    feature_id: str = ""
    title: str = ""
    criteria: list[Criterion] = field(default_factory=list)
    defects: list[Defect] = field(default_factory=list)
    summary: str = ""
    #: what the ledger asked for, so staleness is detectable without trusting the file's own words
    expected: list[str] = field(default_factory=list)
    expected_fp: str = ""
    model: str = ""
    tokens: int = 0
    wall_s: float = 0.0
    ts: float = 0.0

    @property
    def expected_count(self) -> int:
        return len(self.expected)

    @property
    def met(self) -> int:
        return sum(1 for c in self.criteria if c.credited)

    @property
    def unmet(self) -> int:
        return max(0, self.expected_count - self.met)

    @property
    def unevaluated(self) -> int:
        """Criteria the answer simply did not address (missing rows, not `met: false`)."""
        seen = {fingerprint([c.text]) for c in self.criteria}
        return sum(1 for want in self.expected if fingerprint([want]) not in seen)

    @property
    def blocking(self) -> list[Defect]:
        return [d for d in self.defects if d.blocking]

    def to_dict(self) -> dict[str, Any]:
        return {"feature": self.feature_id, "title": self.title,
                "criteria": [{"text": c.text, "met": bool(c.met), "evidence": c.evidence}
                             for c in self.criteria],
                "defects": [{"summary": d.summary, "severity": d.severity, "repro": d.repro}
                            for d in self.defects],
                "summary": self.summary,
                "expected": self.expected, "expected_fp": self.expected_fp or fingerprint(self.expected),
                "model": self.model, "tokens": self.tokens, "wall_s": round(self.wall_s, 2),
                "ts": self.ts or time.time(),
                "met": self.met, "unmet": self.unmet, "unevaluated": self.unevaluated}


# --------------------------------------------------------------------------- asking
def _extract(blob: str) -> dict[str, Any] | None:
    text = (blob or "").strip()
    if not text:
        return None
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if not (0 <= start < end):
            return None
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def ask(client, *, feature: Any, expected: list[str], verdict: str = "", diff: str = "",
        frame_note: str = "", model: str = "", bill: Any = None) -> Report | None:
    """One strict-schema completion: does the finished feature satisfy each criterion?

    Returns **None** when there is no answer to believe — no client, a transport fault, or output
    that will not parse. The caller turns that into breaches; it must never become a default pass.

    `bill` is called with the raw response so the caller can put this completion in the cost ledger:
    it is inference the *loop* asked for, outside any role session, and an unbilled question is a
    cost figure that quietly reads as zero.
    """
    if client is None or not hasattr(client, "complete") or not expected:
        return None
    t0 = time.time()
    prompt = (
        f"Feature: {getattr(feature, 'title', '')!r}\n"
        f"Criteria to judge, one row each:\n" + "\n".join(f"- {c}" for c in expected) + "\n\n"
        f"Engine verify output (the only proof that anything ran):\n{(verdict or '(none captured)')[:4000]}\n\n"
        f"Frame review: {frame_note or '(no frame reviewed)'}\n\n"
        f"Diff:\n{(diff or '(not available)')[:8000]}"
    )
    try:
        res = client.complete(prompt, system=SYSTEM, thinking=False, max_tokens=900,
                              extra={"response_format": {
                                  "type": "json_schema",
                                  "json_schema": {"name": "acceptance_review",
                                                  "schema": CRITERIA_SCHEMA, "strict": True}}})
        if callable(bill):
            try:
                bill(res)
            except Exception:                                    # noqa: BLE001 - billing never wins
                log.debug("acceptance completion could not be billed", exc_info=True)
    except Exception as exc:                                    # noqa: BLE001 - no answer is an answer
        log.info("acceptance review unavailable: %s", exc)
        return None

    data = _extract(getattr(res, "text", "") or "")
    if not data or not isinstance(data.get("criteria"), list):
        log.info("acceptance review unparseable: %r", (getattr(res, "text", "") or "")[:160])
        return None

    rows: list[Criterion] = []
    for row in data["criteria"]:
        if not isinstance(row, dict):
            continue
        text = " ".join(str(row.get("text") or "").split())[:200]
        if not text:
            continue
        rows.append(Criterion(text=text, met=bool(row.get("met")),
                              evidence=" ".join(str(row.get("evidence") or "").split())[:300]))
    if not rows:
        # `{"criteria": []}` is the model declining to look at anything. Treating it as a valid
        # empty review would make the gate compute `0 of N unmet` and ship.
        log.info("acceptance review answered no criteria at all")
        return None

    defects: list[Defect] = []
    for row in (data.get("defects") or []):
        if not isinstance(row, dict):
            continue
        sev = str(row.get("severity") or "minor").lower()
        defects.append(Defect(summary=" ".join(str(row.get("summary") or "").split())[:300],
                              severity=sev if sev in SEVERITIES else "minor",
                              repro=" ".join(str(row.get("repro") or "").split())[:300]))

    usage = getattr(res, "usage", None)
    # `Usage` exposes `total` (prompt + completion); reading a `total_tokens` attribute that does not
    # exist is how this lane first reported a 0-token review for a call that plainly cost tokens.
    tokens = int(getattr(usage, "total", 0) or (int(getattr(usage, "prompt_tokens", 0) or 0)
                                                + int(getattr(usage, "completion_tokens", 0) or 0)))
    wall = float(getattr(res, "wall_s", 0.0) or 0.0) or (time.time() - t0)
    return Report(feature_id=str(getattr(feature, "id", "") or ""),
                  title=str(getattr(feature, "title", "") or ""),
                  criteria=rows, defects=defects,
                  summary=" ".join(str(data.get("summary") or "").split())[:600],
                  expected=list(expected), expected_fp=fingerprint(expected),
                  model=model or str(getattr(res, "model", "") or ""),
                  tokens=tokens, wall_s=wall, ts=time.time())


# --------------------------------------------------------------------------- storing
def path_for(workspace: Path | str, feature_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", str(feature_id or "feature"))[:80]
    # A feature id is model/ledger text; it may not walk out of the acceptance directory, and a
    # name of "."/".." (or one that still contains a `..` run) is not a file we will write.
    safe = safe.replace("..", "-").strip(".-_") or "feature"
    return Path(workspace) / ACCEPTANCE_DIR / f"{safe}.json"


def write_report(workspace: Path | str, report: Report) -> Path:
    p = path_for(workspace, report.feature_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)                                              # never leave a half-written verdict
    return p


def load_report(workspace: Path | str, feature_id: str) -> Report | None:
    """The stored verdict, or None. A corrupt file reads as absent: there is no verdict to believe."""
    p = path_for(workspace, feature_id)
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("criteria"), list):
        return None
    return Report(feature_id=str(raw.get("feature") or feature_id),
                  title=str(raw.get("title") or ""),
                  criteria=[Criterion(str(r.get("text") or ""), bool(r.get("met")),
                                      str(r.get("evidence") or ""))
                            for r in raw["criteria"] if isinstance(r, dict)],
                  defects=[Defect(str(r.get("summary") or ""),
                                  str(r.get("severity") or "minor").lower()
                                  if str(r.get("severity") or "").lower() in SEVERITIES else "minor",
                                  str(r.get("repro") or ""))
                           for r in (raw.get("defects") or []) if isinstance(r, dict)],
                  summary=str(raw.get("summary") or ""),
                  expected=[str(c) for c in (raw.get("expected") or [])],
                  expected_fp=str(raw.get("expected_fp") or ""),
                  model=str(raw.get("model") or ""),
                  tokens=int(raw.get("tokens") or 0),
                  wall_s=float(raw.get("wall_s") or 0.0),
                  ts=float(raw.get("ts") or 0.0))


def is_current(workspace: Path | str, feature_id: str, expected: list[str]) -> bool:
    """Does the stored verdict answer *these* criteria? Words matter: a reworded criterion is a new claim."""
    if not expected:
        return True
    rep = load_report(workspace, feature_id)
    if rep is None:
        return False
    return bool(rep.expected_fp) and rep.expected_fp == fingerprint(expected)


# ----------------------------------------------------------------------------- gating
def breaches(report: Report | None, expected: list[str]) -> list[str]:
    """Why this feature is not entitled to the word `done`, in the order an operator can act on.

    Called with the report the lane produced and the criteria the ledger asked for. An empty list
    means every criterion was answered *with evidence* and nothing blocking was found.
    """
    if not expected:
        return []
    if report is None:
        return [f"no acceptance review for {len(expected)} acceptance criteria — nobody checked them"]
    out: list[str] = []
    if report.expected_fp != fingerprint(expected):
        out.append("the acceptance review answered a different criterion list (the ledger changed "
                   "since it was written)")
    if report.unevaluated:
        out.append(f"{report.unevaluated} of {len(expected)} criteria were never answered")
    elif report.unmet:
        out.append(f"{report.unmet} of {len(expected)} acceptance criteria are not met "
                   f"(or were ticked without evidence)")
    for d in report.blocking[:3]:
        out.append(f"{d.severity} defect: {d.summary}"
                   + (f" (repro: {d.repro})" if d.repro else ""))
    return out


def summarise(report: Report | None, expected: list[str]) -> str:
    """One line for the feed/CLI: the tally first, then the reason it is not greener."""
    if not expected:
        return "acceptance · none agreed for this feature"
    if report is None:
        return f"acceptance · ?/{len(expected)} UNREVIEWED"
    return (f"acceptance · {report.met}/{len(expected)} met"
            + (f" · {len(report.blocking)} blocking" if report.blocking else "")
            + (f" · {report.unevaluated} unanswered" if report.unevaluated else ""))
