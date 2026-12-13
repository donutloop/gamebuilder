"""Architecture Decision Records: one decision, written before the code it decides about.

The architecture document (rule 35, `core/architecture.py`) says what the modules are. This lane says
**why**, per change, in a form a machine can require: an accepted ADR must exist for a code file
*before* that file is written, and it must still be about the bytes it was earned against.

Why a lane and not a paragraph in a prompt. The evidence ledger exists because "I ran the tests" is not
a test run; the acceptance gate exists because "the criteria are met" is not a criterion. Same failure
here: an engineer that writes `scripts/score.gd` and then types "we keep the score in one place because
it is read from three" has produced a caption, not a decision — and the reviewer reads a caption as
approval of a design nobody chose. So the write is *gated on the record* (`require()` below, called from
`Agent.execute_tool` the way `read-first` is), and the commit is scored on it (`adr-missing`,
`adr-after-the-fact` in `core/quality.py`).

Four rules the rest of the repo already learned the hard way, repeated here because this lane has the
same shape:

* **the file is the measurement** — the machine truth is `.gamebuilder/adr/<id>.json`; `docs/adr/` is
  generated from the dataclass and asserted byte-equal to the render, so the human doc cannot drift;
* **absence is unknown, never approved** — no ADR is not an accepted ADR, and a directory that cannot
  be read answers `unknown`, not `[]`-means-clean;
* **currency** — a decision is about the bytes it was written for; an ADR whose `decided_at` postdates
  the file it covers is an *after-the-fact* caption and is named as such;
* **it may refuse, require and speak; it may never make a feature pass.** No gate reads this module to
  grant anything, and the prose of an ADR is data: scrubbed of withheld tool names, never a wider scope.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

log = logging.getLogger("gamebuilder.adr")

#: Where the machine truth lives, and what the human docs are generated into.
ADR_DIR = "adr"                      # <workspace>/.gamebuilder/adr/<id>.json
DOC_DIR = "adr"                      # <workspace>/docs/adr/<id>.md  (+ README.md index)

STATUSES = ("proposed", "accepted", "rejected", "superseded")

#: Paths the write gate speaks about. Scenes and scripts are authored by a role; `project.godot`,
#: `.godot/**` and `.import` sidecars are written by the engine, and gating them would be refusing a
#: role to do a thing the engine already did.
CODE_EXTS = (".gd", ".gdshader", ".tscn", ".tres")
#: Files the loop itself writes into the project — never an author's code, never gated, never missing.
SKIP_PREFIXES = (".gamebuilder/", ".qabuilder/", ".godot/", "docs/")

#: A decision is a sentence, not a tag. Two words is a label; the shortest honest "why" in the fixtures
#: this lane was written against was a clause, and a clause is ~24 characters.
MIN_DECISION = 24
MAX_FIELDS = {"title": 120, "context": 2000, "decision": 4000, "consequences": 2000}
MAX_AFFECTS = 32


# --------------------------------------------------------------------- the record --
@dataclass
class ADR:
    """One decision. `decided_at` is the timestamp the *gate* checks, and it is 0 until accepted."""

    id: str = ""
    title: str = ""
    status: str = "accepted"
    context: str = ""
    decision: str = ""
    consequences: str = ""
    affects: list[str] = field(default_factory=list)
    created: float = 0.0
    decided_at: float = 0.0            # 0.0 = never accepted: an unaccepted record gates nothing
    author: str = ""
    role: str = ""
    feature: str = ""
    arch_fingerprint: str = ""         # which module contract this decision was written against
    supersedes: list[str] = field(default_factory=list)
    superseded_by: str = ""
    evidence: list[str] = field(default_factory=list)
    source: str = "agent"              # agent | model | operator

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "status": self.status,
                "context": self.context, "decision": self.decision,
                "consequences": self.consequences, "affects": list(self.affects),
                "created": self.created, "decided_at": self.decided_at,
                "author": self.author, "role": self.role, "feature": self.feature,
                "arch_fingerprint": self.arch_fingerprint, "supersedes": list(self.supersedes),
                "superseded_by": self.superseded_by, "evidence": list(self.evidence),
                "source": self.source}

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "ADR":
        def _list(key: str) -> list[str]:
            val = raw.get(key)
            return [str(x) for x in val if str(x).strip()] if isinstance(val, list) else []
        return ADR(
            id=str(raw.get("id") or ""), title=str(raw.get("title") or ""),
            status=str(raw.get("status") or "accepted"),
            context=str(raw.get("context") or ""), decision=str(raw.get("decision") or ""),
            consequences=str(raw.get("consequences") or ""), affects=_list("affects"),
            created=_num(raw.get("created")), decided_at=_num(raw.get("decided_at")),
            author=str(raw.get("author") or ""), role=str(raw.get("role") or ""),
            feature=str(raw.get("feature") or ""),
            arch_fingerprint=str(raw.get("arch_fingerprint") or ""),
            supersedes=_list("supersedes"), superseded_by=str(raw.get("superseded_by") or ""),
            evidence=_list("evidence"), source=str(raw.get("source") or "agent"))

    def fingerprint(self) -> str:
        """Identity of the *decision*. Timestamps, authorship and cost are excluded: re-saving the
        same decision is the same decision, and a review keyed on a clock reading is a review of
        nothing."""
        blob = json.dumps({"title": self.title, "decision": self.decision,
                           "context": self.context, "consequences": self.consequences,
                           "affects": sorted(self.affects),
                           "supersedes": sorted(self.supersedes)},
                          sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    def covers(self, path: str) -> bool:
        """Does this decision govern that project path?

        Matching is on the *project-relative* posix path, so an author can write `scripts/score.gd`,
        `res://scripts/score.gd` or `scripts/**/*.gd` and mean the same thing. A path the author did
        not name is not governed by them — that is the whole point of `affects`.
        """
        want = _norm(path)
        if not want:
            return False
        for pat in self.affects:
            g = _norm_glob(pat)
            if not g:
                continue
            # `scripts/**/*.gd` is how an author writes "any depth", but fnmatch's `*` already crosses
            # `/`, so the pattern as-typed needs two separators and would miss the file one level in
            # — i.e. it would refuse the very writes it was written to govern. Both readings match.
            for cand in (g, g.replace("/**/", "/"), g.replace("**", "*")):
                if cand and fnmatch.fnmatchcase(want, cand):
                    return True
            # `scripts/score.gd` named as a directory ("everything under scripts/") governs its
            # contents, and an author who writes `scripts/score.gd` for a directory means exactly that.
            if want.startswith(g.rstrip("/*") + "/"):
                return True
        return False


def _num(v: Any) -> float:
    try:
        return float(v or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _norm(path: str) -> str:
    """Project-relative posix path, `res://` and separators normalised. Empty for anything that
    cannot be placed inside the project (absolute paths, traversal) — the caller treats empty as
    "not a code path", never as "matches".
    """
    p = str(path or "").strip().replace("\\", "/")
    if not p:
        return ""
    p = re.sub(r"^res://+", "", p)
    p = re.sub(r"^[A-Za-z]:/+", "", p)
    if p.startswith("/"):
        return ""                                    # absolute: not ours to judge
    parts = [s for s in p.split("/") if s not in ("", ".")]
    if ".." in parts:
        return ""                                    # traversal: the jail's problem, not this lane's
    return "/".join(parts)


def _norm_glob(pattern: str) -> str:
    g = _norm(pattern)
    if not g:
        return ""
    # `**` in an author's glob already means "any depth"; fnmatch's `*` crosses `/`, which is what a
    # non-specialist means by `scripts/*`, so leaving it as-written is the least-surprising rule.
    return g


def is_code_path(path: str) -> bool:
    """Is this path something an ADR can be *about*? Engine-written and generated files are not."""
    want = _norm(path)
    if not want:
        return False
    if want.endswith("/") or any(want.startswith(p) for p in SKIP_PREFIXES):
        return False
    # A `.import` sidecar and a `.godot` cache are written by the engine on the role's behalf.
    if want.endswith(".import") or want.endswith(".uid") or "/.godot/" in f"/{want}":
        return False
    return want.endswith(CODE_EXTS)


def new_id(title: str, decision: str, existing: Iterable[str]) -> str:
    """`adr-<slug>-<hash>`, stable for the same decision and unique against what is already stored.

    Deliberately *not* a counter: two sessions racing to number the next ADR is the classic
    lost-update, and the id is the filename.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", str(title or "").lower()).strip("-")[:40] or "decision"
    base = hashlib.sha256(f"{slug}|{decision}".encode("utf-8")).hexdigest()[:8]
    cand, n = f"adr-{slug}-{base}", 2
    seen = set(existing)
    while cand in seen:
        cand = f"adr-{slug}-{base}-{n}"
        n += 1
    return cand


def validate(raw: dict[str, Any], *, now: float | None = None,
             known_ids: Iterable[str] = ()) -> tuple[ADR | None, list[str]]:
    """Build an ADR from an author's dict, or refuse with the field named. Never coerces.

    Every refusal here exists because the alternative — filling the hole with something plausible —
    is how a required artefact becomes a form: an empty `affects` would match nothing (so nothing is
    gated) or everything (so the gate is decorative), and a `decided_at` the author forgot would turn
    "before the code" into a coin flip.
    """
    problems: list[str] = []
    if not isinstance(raw, dict):
        return None, ["adr-invalid: the record is not an object"]
    title = str(raw.get("title") or "").strip()
    decision = str(raw.get("decision") or "").strip()
    context = str(raw.get("context") or "").strip()
    consequences = str(raw.get("consequences") or "").strip()
    status = str(raw.get("status") or "accepted").strip().lower()
    affects_raw = raw.get("affects")
    author = str(raw.get("author") or "").strip()
    role = str(raw.get("role") or "").strip()
    feature = str(raw.get("feature") or "").strip()
    arch_fp = str(raw.get("arch_fingerprint") or "").strip()
    source = str(raw.get("source") or "agent").strip().lower()

    if len(title) < 4:
        problems.append('adr-invalid.title: a decision needs a title a reviewer can disagree with '
                        f'(≥4 characters), got {title!r}')
    if len(decision) < MIN_DECISION:
        problems.append(f"adr-invalid.decision: {decision!r} is a label, not a decision "
                        f"(≥{MIN_DECISION} characters: what you chose, and over what)")
    if status not in STATUSES:
        problems.append(f"adr-invalid.status: {status!r} is not one of {list(STATUSES)}")
    if source not in ("agent", "model", "operator"):
        problems.append(f"adr-invalid.source: {source!r} is not agent|model|operator")

    affects: list[str] = []
    if not isinstance(affects_raw, list) or not affects_raw:
        problems.append('adr-invalid.affects: a decision must name the files it governs — e.g. '
                        '["scripts/score.gd", "scripts/hud.gd"] or ["scripts/**/*.gd"]; with no '
                        'affects it gates nothing and every future write is ungoverned')
    else:
        for a in affects_raw[:MAX_AFFECTS + 1]:
            g = _norm(str(a))
            if not g:
                problems.append(f"adr-invalid.affects: {a!r} cannot be placed inside the project "
                                "(no absolute paths, no traversal, no res:// escaping the root)")
            elif any(ch in g for ch in "?["):
                problems.append(f"adr-invalid.affects: {a!r} uses a glob character this lane does "
                                "not accept — use * for any run of characters")
            else:
                affects.append(g)
        if len(affects_raw) > MAX_AFFECTS:
            problems.append(f"adr-invalid.affects: {len(affects_raw)} paths is a sweep, not a "
                            f"decision (max {MAX_AFFECTS}; name a subtree like scripts/** instead)")

    known = set(known_ids)
    sup_raw = raw.get("supersedes") or []
    supersedes = [str(s).strip() for s in sup_raw if str(s).strip()] if isinstance(sup_raw, list) else []
    if not isinstance(sup_raw, list):
        problems.append("adr-invalid.supersedes: must be a list of ADR ids")
    for s in supersedes:
        if known and s not in known:
            problems.append(f"adr-invalid.supersedes: {s} is not a recorded decision — nothing to "
                            "replace")
    if not supersedes and status == "superseded":
        problems.append("adr-invalid.status: a superseded record must say what supersedes it "
                        "(superseded_by), or the decision is simply gone")

    for key, val in (("title", title), ("context", context), ("decision", decision),
                     ("consequences", consequences)):
        if len(val) > MAX_FIELDS[key]:
            problems.append(f"adr-invalid.{key}: {len(val)} characters over the {MAX_FIELDS[key]} "
                            "this record is read for — say the thing once")

    if problems:
        return None, problems

    ts = float(now if now is not None else time.time())
    decided = _num(raw.get("decided_at"))
    if status == "accepted" and not decided:
        decided = ts                                   # the moment it was agreed is *now*, never later
    if status == "accepted" and decided > ts + 1.0:
        problems.append("adr-invalid.decided_at: a decision cannot be agreed in the future")
        return None, problems

    ident = str(raw.get("id") or "").strip() or new_id(title, decision, known)
    return ADR(id=ident, title=title, status=status, context=context, decision=decision,
               consequences=consequences, affects=affects, created=_num(raw.get("created")) or ts,
               decided_at=decided if status == "accepted" else 0.0,
               author=author, role=role, feature=feature, arch_fingerprint=arch_fp,
               supersedes=supersedes, superseded_by=str(raw.get("superseded_by") or "").strip(),
               evidence=[str(e) for e in (raw.get("evidence") or []) if str(e).strip()],
               source=source), []


# ---------------------------------------------------------------------- the store --
class ADRStore:
    """`.gamebuilder/adr/*.json` — the truth; `docs/adr/` — the rendering of it.

    Not pruned. A decision that a commit cites is load-bearing forever, exactly like a capture a
    ledger still points at (rule 27): deleting one would turn "the code is justified" into a refusal
    indistinguishable from the box having lost the justification.
    """

    def __init__(self, workspace: Path | str, *, clock: Callable[[], float] | None = None) -> None:
        self.ws = Path(workspace)
        self.dir = self.ws / ".gamebuilder" / ADR_DIR
        self.docs = self.ws / "docs" / DOC_DIR
        self._clock = clock or time.time

    # -- reads
    def all(self) -> list[ADR]:
        """Every readable record, oldest first. An unreadable one is *kept and reported*, never skipped
        quietly: `corrupt` names the file a person can open."""
        self.corrupt: list[str] = []
        out: list[ADR] = []
        if not self.dir.is_dir():
            return out
        for p in sorted(self.dir.glob("*.json")):
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                self.corrupt.append(p.name)
                log.warning("the ADR %s is unreadable and was left in place for a person to read",
                            p.name)
                continue
            if not isinstance(raw, dict):
                self.corrupt.append(p.name)
                continue
            rec = ADR.from_dict(raw)
            if not rec.id:
                rec.id = p.stem
            out.append(rec)
        out.sort(key=lambda a: (a.decided_at or a.created, a.id))
        return out

    def get(self, ident: str) -> ADR | None:
        records = self.all()
        raw = (ident or "").strip().replace("\\", "/")
        if not raw:
            return None
        for a in records:
            if a.id == raw:
                return a
        # The index (`docs/adr/README.md`) emits each record as a *path* (`./<id>.md`) and the write
        # gate's refusal names the doc too, so a reader handed the path must be able to ask for the
        # record: the directory and the suffix are notation, not a different decision (rule 21 — a
        # name a producer emits is checked against the producer). On `snake_13122026` a role read the
        # index, took `docs/adr/<id>.md`, and was told "no decision … is recorded" about a decision
        # that was accepted and on disk. An exact id still wins; a leaf that matches nothing stays
        # unresolved rather than guessing.
        leaf = raw.rsplit("/", 1)[-1]
        for suffix in (".md", ".json"):
            if leaf.lower().endswith(suffix):
                leaf = leaf[: -len(suffix)]
                break
        for a in records:
            if a.id == leaf:
                return a
        return None

    def ids(self) -> list[str]:
        return [a.id for a in self.all()]

    # -- writes
    def save(self, adr: ADR) -> Path:
        """Write the record, then re-render the docs from what is on disk.

        The render is *after* the write and reads the store back, so `docs/adr/` can never describe a
        record that failed to land — a doc that gets ahead of the truth is the drift this lane exists
        to refuse.
        """
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{adr.id}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(adr.as_dict(), indent=2, sort_keys=True, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, path)
        try:
            self.render()
        except OSError as exc:                                       # noqa: BLE001 - a doc, not a fault line
            log.warning("the ADR index could not be written: %s", exc)
        return path

    def supersede(self, old_id: str, new_id: str) -> bool:
        """Retire one decision in favour of another. Nothing is deleted."""
        old = self.get(old_id)
        if old is None:
            return False
        old.status = "superseded"
        old.superseded_by = new_id
        self.save(old)
        return True

    # -- rendering (generated: the human doc is a function of the dataclass)
    def render(self) -> list[Path]:
        records = self.all()
        self.docs.mkdir(parents=True, exist_ok=True)
        written = [self.docs / "README.md"]
        (self.docs / "README.md").write_text(render_index(records), encoding="utf-8")
        for a in records:
            p = self.docs / f"{a.id}.md"
            p.write_text(render(a), encoding="utf-8")
            written.append(p)
        # An ADR that was superseded still gets its own page: the point of the register is that
        # decisions are *retired with a reason*, not erased.
        return written


# ------------------------------------------------------------------ the questions --
@dataclass
class Coverage:
    """What the register says about a set of paths. Built in one place so the bar, the tool and the
    write gate cannot grow three answers to "is this change decided?".

    `unknown` is a state, not a shrug: when the store could not be read, `missing` stays empty and
    nothing may be concluded — an empty list read as "all covered" is the confident zero.
    """

    checked: int = 0
    covered: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    after_the_fact: list[str] = field(default_factory=list)
    unknown: bool = False
    unreadable: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"checked": self.checked, "covered": list(self.covered),
                "missing": list(self.missing), "after_the_fact": list(self.after_the_fact),
                "unknown": self.unknown, "unreadable": list(self.unreadable)}


def coverage(store: ADRStore, paths: Iterable[str], *, workspace: Path | str | None = None,
             mtime: Callable[[str], float] | None = None) -> Coverage:
    """For each code path: is there an accepted decision, and does it predate the bytes?

    `adr-after-the-fact` is checked against the file's own mtime rather than against a timestamp the
    loop wrote down: the filesystem is the witness that the code existed before someone claimed to
    have chosen it, and a ledger of our own write times would be a second, contradicting memory of the
    same event.
    """
    cov = Coverage()
    accepted = [a for a in store.all() if a.status == "accepted" and a.decided_at]
    cov.unreadable = list(getattr(store, "corrupt", []) or [])
    if cov.unreadable:
        # Records a person has not resolved: the ones they govern stay unknown, and unknown never
        # passes. It does not make every other answer unknown — that would let a torn file mute the
        # whole lane, which is a wedge wearing a caution.
        cov.unknown = True
    root = Path(workspace) if workspace is not None else store.ws
    raw_stamp = mtime or (lambda rel: _mtime(root, rel))

    def stamp(rel: str) -> float:
        # A caller's table may simply not know the file (`dict.get`), and "unknown" is not "0 seconds
        # old": unknown means the file is not on disk, which coverage() reads as "being created".
        try:
            return float(raw_stamp(rel) or 0.0)
        except (TypeError, ValueError):
            return 0.0
    for path in paths:
        if not is_code_path(path):
            continue
        cov.checked += 1
        want = _norm(path)
        hits = [a for a in accepted if a.covers(want)]
        if not hits:
            cov.missing.append(want)
            continue
        ts = stamp(want)
        if ts <= 0:
            # The file is not on disk (yet): a new file being created by this very call has no mtime
            # to contradict anyone, so coverage is creditable and the write gate was the check.
            cov.covered.append(want)
            continue
        if any(a.decided_at <= ts + 1.0 for a in hits):
            cov.covered.append(want)
        else:
            cov.after_the_fact.append(want)
    return cov


def _mtime(root: Path, rel: str) -> float:
    try:
        return (root / rel).stat().st_mtime
    except OSError:
        return 0.0


# --------------------------------------------------------------------------- writing
#
# Three sentences used to be the whole cost of this door, and one run could not pay them. The gate
# asks for six filled sections; the project already holds a module contract that says who owns each
# state value, what api it exposes and which facts it reports — and the session whose author died with
# **26 reads to 1 write** spent its clock on exactly that question. `draft_for` is the bridge: it
# renders a decision **from the contract**, and stamps where each line came from. It fills only what the
# caller left blank, it is opt-in per call, and it refuses rather than pads — a decision the loop
# drafted by itself is still a receipt a person can read and disagree with, provided it says so.

def _module_for(arch: Any, path: str) -> Any:
    """The contract module that owns `path`.

    Delegates to `Architecture.contract()` rather than matching here: "which module owns this file" is
    one question with one answer in this repo, and a second matcher in this lane would disagree with
    the four gates about which files are the author's (rule 19's two-answers bug, in the lane whose job
    is to quote the contract).
    """
    if arch is None:
        return None
    try:
        return arch.contract(str(path or "").strip())
    except Exception:                                                # noqa: BLE001 - a helper, not a gate
        return None


def _joined(items: Any, n: int = 6, tick: bool = True) -> str:
    got = [str(i) for i in (items or []) if str(i).strip()][:n]
    return ", ".join(f"`{g}`" if tick else g for g in got)

def _module_via_verify(arch: Any, path: str) -> Any:
    """The module whose `verify` command names `path` — a test file the contract *promises*.

    The contract promises its test files through each module's `verify` (e.g. main.gd is verified by
    `tests/test_main.gd::test_all_systems_connected`), but a test file is not itself a module, so
    `Architecture.contract()` owns none of them and the draft bridge dead-ended on exactly the files
    the contract itself promised — measured on 2026-12-07, where all nine promised test files were
    unowned and the ADR gate refused every write to them. A test file is a deliverable of the module
    it verifies, so it is attributed to that module.
    """
    if arch is None:
        return None
    want = _norm(path)
    if not want:
        return None
    for c in (getattr(arch, "contracts", None) or []):
        v = str(getattr(c, "verify", "") or "")
        if not v:
            continue
        for part in re.split(r"[,;\s]+", v):
            f = part.split("::", 1)[0].strip()
            if not f:
                continue
            fn = _norm(f)
            # A path-segment boundary, so `main.gd` never matches `test_main.gd`.
            if fn and (fn == want or fn.endswith("/" + want) or want.endswith("/" + fn)):
                return c
    return None


def draft_for(arch: Any, paths: list[str], *, feature: str = "") -> dict[str, Any]:
    """A submittable decision rendered from the module contract, or `{}` when there is nothing to draft.

    No contract, or no module claiming this file, is a named absence — the tool then refuses and says
    which, instead of padding six sections with the author's name and a shrug. A file the contract
    does not own but whose module's `verify` command names (a promised test file) is drafted from
    that module, because it is the module's deliverable.
    """
    want = [_norm(p) for p in paths if str(p).strip()]
    if arch is None or not want:
        return {}
    module = _module_for(arch, want[0])
    via_verify = module is None
    if module is None:
        module = _module_via_verify(arch, want[0])
    if module is None:
        return {}
    name = (str(getattr(module, "class_name", "") or "").strip()
            or Path(str(getattr(module, "path", "") or want[0])).stem)
    purpose = str(getattr(module, "purpose", "") or "").strip()
    api, signals = getattr(module, "api", []) or [], getattr(module, "signals", []) or []
    reports, deps = getattr(module, "reports", []) or [], getattr(module, "depends_on", []) or []
    owns = list(getattr(module, "owns_state", []) or [])
    writes = [w for w in (getattr(module, "writes", []) or []) if str(w).strip()]
    handles = list(getattr(module, "handles", []) or [])
    verify = str(getattr(module, "verify", "") or "").strip()
    # The document's own ownership map, quoted rather than re-derived: the contract says who owns each
    # state value globally, and quoting it is what makes the decision checkable against the gates.
    owned_elsewhere = sorted(k for k, v in (getattr(arch, "state_owners", {}) or {}).items()
                             if _norm(str(v)) == _norm(str(getattr(module, "path", ""))) or k in owns)
    owns = owns or owned_elsewhere

    mod_path = _norm(str(getattr(module, "path", "") or want[0]))
    if via_verify:
        first_clause = (f"{want[0]} is the test deliverable of {mod_path} (class `{name}`), which the "
                        f"module contract names as the owner of "
                        f"{_joined(owns, 6, False) or 'its own state'} and verifies with "
                        f"`{verify or 'the command named in the contract'}`:")
    else:
        first_clause = (f"The module contract names {mod_path} "
                        f"(class `{name}`) as the owner of "
                        f"{_joined(owns, 6, False) or 'its own state'}:")
    context = " ".join(x for x in (
        first_clause,
        purpose,
        (f"Systems: {_joined(getattr(module, 'systems', []) or [], 4, False)}."
         if getattr(module, "systems", None) else ""),
        (f"Handles input: {_joined(handles, 4, False)}." if handles else ""),
        (f"Persists: {_joined(writes, 3, False)}." if writes else ""),
        f"Feature in progress: {feature}." if feature else "",
    ) if str(x).strip()).strip()
    decision = " ".join(x for x in (
        f"`{name}` is the only module that writes "
        + (_joined(owns, 6, False) if owns else "its own state")
        + ", and it reaches the rest of the game through "
        + (_joined(api, 4) if api else "the api named in the contract")
        + ((" and the signals " + _joined(signals, 3)) if signals else "") + ".",
        "Nothing else writes those values and nothing reaches into the node for them.",
    ) if str(x).strip()).strip()
    consequences = " ".join(x for x in (
        "Anything else that needs these values reads them or asks; a second writer is a contract "
        "break and the drift gate names it.",
        (f"Depends on {_joined(deps, 4, False)}." if deps else "Depends on nothing the contract "
                                                              "declares."),
        (f"Reports {_joined(reports, 4)} so the rule and causal lanes can measure it." if reports
         else "Reports nothing yet — an unreported fact is measured as unevidenced, so this module "
              "owes the loop a `report` call before any rule about its state can be judged."),
        (f"Decided checkable by `{verify}`." if verify else ""),
    ) if str(x).strip()).strip()
    # A title cut mid-clause reads like a truncated file, so: the first clause of the purpose, or the
    # ownership sentence, never half a sentence.
    brief = (purpose.split(":", 1)[-1].split(".", 1)[0].split(",", 1)[0].strip()
             or f"the contract's owner of {_joined(owns, 3, False) or 'its state'}")
    return {
        "title": f"{name}: {brief[:80]}",
        "context": context, "decision": decision, "consequences": consequences,
        "affects": want,
        # The receipts go where the record already renders them — `evidence`, "Evidence cited" — because
        # a drafted decision is not a decision a person argued, and the reviewer is entitled to see
        # which it is without opening the JSON. `source` stays the role's: validate() admits
        # agent|model|operator, and inventing a fourth value here would have the record refused.
        "evidence": [("drafted from .gamebuilder/architecture.json module " + name
                      + (f" via its verify command ({verify})" if via_verify and verify else "")),
                     "sections rendered from the contract: context, decision, consequences"],
    }


def write_hint(paths: list[str], *, seeded: bool = False) -> str:
    """The one sentence every door says when a write has no decision behind it.

    Three places wrote this hint by hand and each taught a different call; the gate's version assumed
    the author already knew the six section names, which is precisely the assumption a stuck session is
    paying for.
    """
    joined = ", ".join(f'"{p}"' for p in paths[:3]) or '"scripts/….gd"'
    if seeded:
        return (f'adr_write(affects=[{joined}], draft_from_contract=true) — the module contract '
                'already says who owns this file, what api it exposes and what it reports, so the six '
                'sections render from it; anything you pass yourself wins, and the record says which '
                'lines came from where')
    return (f'adr_write(title=…, decision=…, consequences=…, affects=[{joined}]) — all six sections, '
            'each 20+ characters, or the register refuses it; '
            f'adr_status(action="draft", paths=[{joined}]) shows the version the module contract '
            'would render')


def require(store: ADRStore, path: str, *, arch: Any = None) -> tuple[bool, str, str]:
    """The write gate's one question: may this file be written right now? `(ok, kind, hint)`.

    Not-applicable is `(True, "", "")`: the engine's own files, docs, and anything that is not a
    role-authored code path are outside this lane. The gate must be able to say "this is none of my
    business" loudly, or it becomes the thing that refuses a screenshot because of an ADR.
    """
    if not is_code_path(path):
        return True, "", ""
    want = _norm(path)
    records = store.all()
    corrupt = list(getattr(store, "corrupt", []) or [])
    accepted = [a for a in records if a.status == "accepted" and a.decided_at]
    if any(a.covers(want) for a in accepted):
        return True, "", ""
    proposed = [a for a in records if a.status == "proposed" and a.covers(want)]
    if proposed:
        return False, "adr-unaccepted", (
            f"{proposed[0].id} already covers {want} but is still {proposed[0].status}; "
            f"adr_write with the same affects once you have decided it — a proposed decision gates a "
            "write, it does not license one")
    if corrupt:
        return False, "unknown", (
            f"the ADR register has unreadable record(s) ({', '.join(corrupt[:3])}) that may cover "
            f"{want}; fix or remove them — the lane will not guess whether your decision is in a "
            "file it could not parse")
    return False, "adr-missing", (
        f"no accepted ADR covers {want}; "
        # An offer that would fail is a hint that costs a turn, so the door is only opened when there
        # really is a contract module behind this file to render the answer from.
        + write_hint([want], seeded=bool(draft_for(arch, [want]))))


# ------------------------------------------------------------------- the rendering --
def render(adr: ADR) -> str:
    """One decision as a human reads it. Generated from the dataclass — never hand-written."""
    decided = (time.strftime("%Y-%m-%d %H:%M", time.localtime(adr.decided_at))
               if adr.decided_at else "*not accepted — decides nothing yet*")
    lines = [f"# {adr.id} — {adr.title or '(untitled)'}", "",
             "> Generated from `.gamebuilder/adr/"
             + f"{adr.id}.json` (fingerprint `{adr.fingerprint()}`, status `{adr.status}`).",
             "> Do not edit this file: change the record and re-render, or this becomes a second,",
             "> contradicting truth.", "",
             f"**Decided:** {decided}",
             f"**By:** {adr.author or '(nobody)'}" + (f" ({adr.role})" if adr.role else "")
             + (f" · feature `{adr.feature}`" if adr.feature else ""),
             f"**Source:** `{adr.source}`", ""]
    if adr.arch_fingerprint:
        lines.append(f"**Against the module contract:** `{adr.arch_fingerprint}`")
        lines.append("")
    if adr.context:
        lines += ["## Context", "", adr.context, ""]
    lines += ["## Decision", "", adr.decision, ""]
    if adr.consequences:
        lines += ["## Consequences", "", adr.consequences, ""]
    lines += ["## Files this governs", ""]
    lines += [f"- `{a}`" for a in adr.affects] or ["- *(none — this record gates nothing)*"]
    lines.append("")
    if adr.supersedes:
        lines += ["## Supersedes", "", ", ".join(f"`{s}`" for s in adr.supersedes), ""]
    if adr.superseded_by:
        lines += ["", f"**Superseded by** `{adr.superseded_by}`", ""]
    if adr.evidence:
        lines += ["## Evidence cited", "", *[f"- {e}" for e in adr.evidence], ""]
    return "\n".join(lines).rstrip() + "\n"


def render_index(records: list[ADR]) -> str:
    """`docs/adr/README.md` — the register, in the order decisions were made."""
    lines = ["# Architecture Decision Records", "",
             "> Generated from `.gamebuilder/adr/*.json`. Do not edit: change the records.", "",
             "A decision is required **before** the code it decides about: `fs_write`, `fs_edit` and",
             "`godot_cli_scene` refuse a code path that no accepted record covers, and the commit bar",
             "refuses a change whose decision is dated after the bytes (`adr-after-the-fact`).", ""]
    if not records:
        lines += ["*No decisions recorded. That is not the same as none needed — it means nobody",
                  "has said why this project is shaped the way it is.*", ""]
        return "\n".join(lines)
    lines += ["| id | title | status | decided | files | by |", "|---|---|---|---|---|---|"]
    for a in records:
        decided = (time.strftime("%Y-%m-%d %H:%M", time.localtime(a.decided_at))
                   if a.decided_at else "—")
        lines.append(f"| [`{a.id}`](./{a.id}.md) | {a.title} | {a.status} | {decided} "
                     f"| {len(a.affects)} | {a.author or '—'} |")
    corrupt = []
    lines.append("")
    if corrupt:
        lines.append(f"*Unreadable records: {', '.join(corrupt)}*")
    return "\n".join(lines) + "\n"
