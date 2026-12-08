"""The two AAA tools the team is allowed to touch: the look target, and the asset budget.

Registered like every other lane — available at planning time, refusing at call time:

* `art_bible` — read or set the look target (`core/art_direction.py`). Setting it is the only way to
  open the look gates, and it refuses anything it could not enforce: a 1:1 key-to-fill ratio, a
  "palette" of words, or a missing frame target all come back as `[bible-invalid]` with the field
  named, because a target nobody can measure is a licence to approve whatever shipped.
* `assets_audit` — the budget read out of the bytes (`core/assets.py`). No engine, no GPU seat, no
  tokens: an agent can ask this before it writes anything, which is the point of measuring art
  offline. A corrupt asset is reported as uncounted rather than as zero triangles.

Both refuse through `ToolError`/failed `ToolResult` so the model gets a hint it can act on, and both
return `data` the chips and the quality bar read — a verdict with no measurement behind it renders as
`?`, never as a plausible number.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.art_direction import ArtBible, BibleError, BibleStore
from ..core.assets import AssetBudget, audit_assets
from ..safety.guard import Tier
from .base import ToolError, ToolResult, ToolSpec


class ArtTools:
    def __init__(self, cfg, jail, wd=None) -> None:
        self.cfg = cfg
        self.jail = jail
        self.wd = wd
        self.workspace = Path(getattr(cfg.paths, "workspace", ".")).expanduser()
        self.store = BibleStore(self.workspace)

    # ------------------------------------------------------------------ bible
    def _bible_from_args(self, fields: dict[str, Any]) -> ArtBible:
        base = self.store.load() or ArtBible()
        for key in ("title", "seed", "palette_rule", "value_rule"):
            if fields.get(key) is not None:
                setattr(base, key, str(fields[key]))
        for key in ("references", "palette", "post", "materials", "readability"):
            if fields.get(key) is not None:
                raw = fields[key]
                if isinstance(raw, str):
                    raw = [p.strip() for p in raw.replace(";", ",").split(",") if p.strip()]
                if key == "materials" and raw and isinstance(raw[0], str):
                    # "wet metal:0.9:0.25" — a form an agent can type in one line
                    parsed = []
                    for item in raw:
                        bits = [b.strip() for b in str(item).split(":")]
                        parsed.append({"name": bits[0],
                                       "metallic": float(bits[1]) if len(bits) > 1 else 0.0,
                                       "roughness": float(bits[2]) if len(bits) > 2 else 0.5})
                    raw = parsed
                if key in ("palette", "references", "post", "readability"):
                    raw = [str(x).strip() for x in raw]
                setattr(base, key, raw)
        for key in ("lighting", "camera", "feel", "perf", "assets"):
            got = fields.get(key)
            if isinstance(got, dict):
                merged = dict(getattr(base, key) or {})
                merged.update({str(k): v for k, v in got.items()})
                setattr(base, key, merged)
        return base

    def bible(self, action: str = "read", fields: dict[str, Any] | None = None,
              role: str = "") -> ToolResult:
        action = (action or "read").lower()
        if action not in ("read", "set", "render"):
            raise ToolError(f"unknown action {action!r}", kind="bad-action",
                            hint="action is read | set | render (render rewrites docs/ART_BIBLE.md "
                                 "from the stored target)")
        if action == "read":
            try:
                b = self.store.load()
            except BibleError as exc:
                raise ToolError(str(exc), kind=exc.kind, hint=exc.hint) from None
            if b is None:
                return ToolResult(False,
                                  error="no art bible yet: the AAA look gates are closed",
                                  kind="no-bible",
                                  hint="the designer authors it — art_bible(action='set', "
                                       "fields={'title': …, 'palette': ['#0b0f1a', …], "
                                       "'lighting': {'key_to_fill': 4}}). An empty target does not "
                                       "open the gates; it hides that nothing was agreed",
                                  data={"art_bible": False})
            problems = b.problems()
            body = f"art bible {b.fingerprint()} — {b.title or '(untitled)'}"
            if problems:
                body += "\n" + "\n".join(f"  ✗ {p}" for p in problems)
            else:
                body += "\n  enforceable: palette, lighting ratio, post stack, feel, frame target"
            return ToolResult(ok=not problems, content=body,
                              data={"art_bible": True, "fingerprint": b.fingerprint(),
                                    "palette": b.entries("palette"), "post": b.entries("post"),
                                    "problems": problems, "fps_target": b.spec("perf").get("fps"),
                                    "polish_bar": None},
                              kind="ok" if not problems else "bible-invalid",
                              error="" if not problems else "; ".join(problems))
        if action == "render":
            b = self.store.load()
            if b is None:
                raise ToolError("nothing to render: no art bible stored", kind="no-bible",
                                hint="art_bible(action='set', fields={…}) first")
            p = self.store.render_doc(b)
            return ToolResult(True, content=f"rendered {p}", data={"doc": str(p), "kind": "doc"})

        b = self._bible_from_args(fields or {})
        try:
            path = self.store.save(b, note=f"set by the {role or 'agent'} role")
        except BibleError as exc:
            raise ToolError(str(exc), kind=exc.kind, hint=exc.hint) from None
        doc = self.store.doc_path
        return ToolResult(
            True,
            content=(f"art bible {b.fingerprint()} set → {path}\n"
                     f"  palette: {', '.join(b.entries("palette")[:6])}\n"
                     f"  lighting: key:fill {b.spec("lighting").get('key_to_fill')}:1, "
                     f"post: {', '.join(b.entries("post")[:4])}\n"
                     f"  feel: {', '.join(f'{k}={v}' for k, v in list(b.spec("feel").items())[:4])}\n"
                     f"  frame target: {b.spec("perf").get('fps')} fps, p95 {b.spec("perf").get('frame_ms_p95')}ms, "
                     f"{b.spec("perf").get('draw_calls')} draws\n"
                     f"  every vision_inspect from now on is judged against this; a change to it "
                     f"invalidates the previous verdicts"),
            data={"art_bible": True, "fingerprint": b.fingerprint(), "path": str(path),
                  "doc": str(doc), "fps_target": b.spec("perf").get("fps")},
            kind="ok")

    # ----------------------------------------------------------------- assets
    def audit(self, only: str = "", budget: dict[str, Any] | None = None) -> ToolResult:
        b = None
        try:
            b = self.store.load()
        except BibleError as exc:
            raise ToolError(str(exc), kind=exc.kind, hint=exc.hint) from None
        numbers = dict(b.spec("assets") if b is not None else {})
        numbers.update({k: v for k, v in (budget or {}).items()
                        if k in AssetBudget.__dataclass_fields__})
        try:
            bud = AssetBudget.from_dict(numbers)
        except (TypeError, ValueError) as exc:
            raise ToolError(f"asset budget is not usable: {exc}", kind="bad-budget",
                            hint="budget keys are max_tris_per_asset, max_tris_total, "
                                 "max_texture_side, max_texture_mp, max_texture_mp_total, "
                                 "require_pbr, max_unreadable") from None
        root = self.workspace
        if only:
            cand = Path(str(only))
            root = cand if cand.is_absolute() else self.workspace / cand
            if self.jail is not None:
                try:
                    root = self.jail.check_read(root)
                except Exception as exc:                       # jail refusal is a tool error
                    raise ToolError(f"asset path refused: {exc}", kind="outside-jail",
                                    hint="audit paths must live inside the workspace") from None
            # `only=` is a PATH, and the model keeps sending it an asset *name* (on
            # snake_03122026, 2026-12-08: `only="snake_body_segment"` for a mesh it had just made).
            # The audit then reported "nothing to audit: … is not a directory" as a budget breach —
            # a mis-called tool billed as a broken project, with no sentence saying what `only=` is.
            # A refusal that cannot be satisfied is a bug report (rule 19): name the door.
            if not root.exists():
                raise ToolError(f"only={only!r} does not exist under the workspace", kind="not-found",
                                hint="`only=` is a path inside the project (one file or a folder, "
                                     "e.g. 'Assets/Generated/snake_head.glb'), not an asset name — "
                                     "omit it to audit the whole project, or pass the file's path")
        audit = audit_assets(root, budget=bud)
        summ = audit.summary()
        top = sorted((a for a in audit.assets if a.kind == "mesh"), key=lambda a: -a.tris)[:5]
        lines = [f"{'budget ok' if audit.ok else 'BUDGET BREACHED'} — {summ['meshes']} mesh(es), "
                 f"{summ['images']} image(s), {summ['tris_total']:,} tris "
                 f"(max {summ['tris_max']:,}), {summ['texture_mp_total']} MP of textures, "
                 f"{summ['pbr_materials']}/{summ['materials']} materials textured-PBR"]
        for a in top:
            lines.append(f"  · {a.path}: {a.tris:,} tris, {a.materials} material(s), "
                         f"{a.width}x{a.height} embedded")
        for breach in audit.breaches[:6]:
            lines.append(f"  ✗ {breach}")
        for note in audit.notes[:3]:
            lines.append(f"  · {note}")
        lines.append("  measured from the files themselves — no engine, no GPU seat; an asset that "
                     "cannot be parsed is counted as nothing, which is a breach, not a zero")
        return ToolResult(ok=audit.ok, content="\n".join(lines),
                          error="" if audit.ok else "asset budget breached",
                          data={"asset_audit": True, **summ},
                          kind="ok" if audit.ok else "asset-budget")

    def status(self) -> ToolResult:
        try:
            b = self.store.load()
        except BibleError as exc:
            return ToolResult(False, error=str(exc), kind=exc.kind, hint=exc.hint)
        lines = [f"art bible: {(b.title or '(untitled)')} ({b.fingerprint()})"
                 if b is not None else "none — the AAA look gates are closed",
                 f"doc: {self.store.doc_path} "
                 f"({'written' if self.store.doc_path.is_file() else 'missing'})"]
        if b is not None:
            lines.append(f"frame target: {b.spec("perf").get('fps')} fps · p95 {b.spec("perf").get('frame_ms_p95')}ms"
                         f" · {b.spec("perf").get('draw_calls')} draws")
        return ToolResult(True, content="\n".join(lines),
                          data={"art_bible": b is not None,
                                "fingerprint": b.fingerprint() if b else "",
                                "problems": b.problems() if b else []},
                          kind="ok")


def specs(tools: ArtTools) -> list[ToolSpec]:
    _fields = {
        "type": "object",
        "properties": {
            "title": {"type": "string"}, "seed": {"type": "string"},
            "palette": {"type": "array", "items": {"type": "string"}},
            "palette_rule": {"type": "string"}, "value_rule": {"type": "string"},
            "references": {"type": "array", "items": {"type": "string"}},
            "materials": {"type": "array", "items": {"type": "string"},
                          "description": "name:metallic:roughness, e.g. 'wet metal:0.9:0.25'"},
            "lighting": {"type": "object"}, "post": {"type": "array", "items": {"type": "string"}},
            "camera": {"type": "object"}, "feel": {"type": "object"},
            "readability": {"type": "array", "items": {"type": "string"}},
            "perf": {"type": "object", "description":
                     "fps, frame_ms_p95, draw_calls — the frame contract the bar enforces"},
            "assets": {"type": "object", "description": "AssetBudget overrides for this project"}},
        "additionalProperties": False,
    }
    return [
        ToolSpec("art_bible",
                 "Read or set the look target the AAA gates enforce (palette, lighting, post, "
                 "camera, feel contract, frame budget). A target that cannot be measured is refused.",
                 {"type": "object", "properties": {
                     "action": {"type": "string", "enum": ["read", "set", "render"],
                                "default": "read"},
                     "fields": _fields,
                     "role": {"type": "string", "default": ""}},
                  "additionalProperties": False},
                 tools.bible, tier=Tier.WRITE, category="art"),
        ToolSpec("assets_audit",
                 "Measure the art budget from the files: triangles, texture megapixels, materials "
                 "that are actually textured-PBR. Offline — no engine, no GPU seat.",
                 {"type": "object", "properties": {
                     "only": {"type": "string", "default": ""},
                     "budget": {"type": "object", "default": {}}},
                  "additionalProperties": False},
                 tools.audit, tier=Tier.READ, category="art"),
        ToolSpec("art_status",
                 "Is there a look target at all, and what frame budget does it commit to?",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 tools.status, tier=Tier.READ, category="art"),
    ]
