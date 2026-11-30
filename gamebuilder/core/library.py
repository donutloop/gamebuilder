"""The open asset library: 50k+ game-ready open-licence assets, *screened by measurement*.

`core/assets.py` reads the bytes of assets the project already owns. This module is about the ones
it does not have yet: the open toolbox the r/aigamedev post announced (50,000 models, sprites,
materials, HDRI, audio and music — Kenney, Poly Haven, ambientCG, KayKit, Amazon BOOM, …), which
publishes a documented public API (`https://patch.gg/api/v1/openapi.json`, "the public API behind
patch.gg, the desktop app and pch") and content-addressed CDN files. Verified against the live API
on this box, 2026-11-14: `/assets/search` answers unauthenticated with 54,681 ready assets, and
`/assets/{id}` hands back variants whose files carry `sha256` + a public URL.

Why a lane instead of a `curl` in a prompt: an agent handed a search box will pull in whatever the
first hit says, and "the first hit" is a string written by someone else in a database. So every
asset must pass through four checks that the model cannot talk its way around:

* **licence** — the SPDX must be on the project's allowlist, and a licence whose duties say
  *attribute* / *include the licence text* may not enter the project until the credit line and the
  licence text are on disk. An unattributed CC-BY prop is not a style problem, it is a legal one,
  and no test suite catches it.
* **budget** — screened against `AssetBudget` *before* the bytes are pulled (the library publishes
  `fit.triangles` / `fit.texture_px` / `mb`), and then again from the bytes after the download.
* **bytes** — the file's own sha256 must match what the API declared, and its magic bytes must be
  the kind of file it claims to be. A mirror that 200-returns a landing page under a `.glb` name is
  a refusal, not a 4 KB "model".
* **claims** — the library's own numbers are corroborated by `core/assets.py`. When the bytes say
  three times the triangles the catalogue did, that is a breach and the file is deleted, because the
  alternative is a project built on numbers nobody verified.

The library's text (titles, descriptions, tags, creator names) is **other people's data**: it is
listed in the API's own `untrusted_fields` and it is quoted and flattened wherever this module puts
it into a tool result. Nothing in here lets a title decide what a role may do.

Two rules came from reading the real records rather than the schema, and both are asserted:

* **the unit is a variant, not a file.** A `material` is five maps (baseColor, normal, roughness,
  metalness, AO/displacement) and a `model` is one GLB that carries its own; choosing "the best file"
  produced a material with no normal map and a receipt that said *vendored*.
* **cheapest is worst.** Each asset publishes `preview` (decimated, postage-stamp maps) beside `web`
  and the LODs. Ranking candidates by size picked the preview every time while still quoting the
  record's headline triangle count — placeholder art with paperwork. `variant_rank()` puts the
  catalogue's own build first, an intentional LOD second, a preview last, and the `aaa` bar refuses a
  preview outright instead of accepting it because it was small.

Deliberately honest about the limits: the search total and the facets are cached and may be an hour
old on the server's side; `capabilities` are the library's judgement for *its* runtime, not a claim
about Godot; and a download that the host gates behind a sign-in comes back as a named refusal
naming the environment variable, never as "no such asset".
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import toolchain as tc
from .assets import AssetBudget, audit_assets

log = logging.getLogger("gamebuilder.library")

#: The published API (see the module docstring). `GB_ASSET_LIBRARY_URL` is the mirror override,
#: spelled the same way `GB_GODOT_URL`/`GB_BLENDER_URL` are spelled by `toolchain.url_env`.
DEFAULT_BASE_URL = "https://patch.gg/api/v1"
OPENAPI_URL = "https://patch.gg/api/v1/openapi.json"
#: The API host and the CDN host: the preflight has to ask about both, because a plan that can
#: search but cannot fetch is a demo, not an asset lane.
HOSTS = ("patch.gg", "assets.patchusercontent.com")

#: Licences that may enter a project without a human deciding first. Measured against the endpoint's
#: own registry on this box: `/assets/licenses/{spdx}` knows exactly these three, and everything on
#: the shelf carries one of them. Anything else is refused with the SPDX named — an allowlist that
#: silently accepted new licences is an allowlist nobody read. Two kinds of name are deliberately
#: absent: **CC-BY-SA** is share-alike, which is an obligation on the shipped game rather than a
#: credit line, and a licence the registry does not list is not pre-approved either — if the shelf
#: gains one, that is the moment to decide, in `GB_ASSET_LIBRARY_LICENSES`, not a rule written in
#: advance by someone who never saw the asset.
SAFE_LICENSES = ("CC0-1.0", "CC-BY-4.0", "MIT")
#: Duties that oblige the project to *do* something before shipping. `attribute` and friends are
#: checked against docs/CREDITS.md by the quality bar; the lane writes the line at vendor time.
CREDIT_DUTIES = ("attribute", "link-license", "include-license-text", "indicate-changes")

#: Extensions the engine can actually open. `capabilities`/`content_type` are the library's words;
#: what matters is whether the engine can load the file afterwards.
LOADABLE_EXTS = {".glb", ".gltf", ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tga",
                 ".hdr", ".exr", ".ogg", ".wav", ".mp3", ".flac", ".obj", ".gltf"}
#: Where each library type lands in the project. The server's own `path` field is used only for its
#: *basename* — a path from the network is never a path on disk (see `safe_filename`).
TYPE_FOLDERS = {"model": "models", "sprite": "sprites", "material": "materials",
                "audio": "audio", "music": "music", "hdri": "hdri", "shader": "shaders",
                "splat": "splats", "animation": "animations", "font": "fonts"}
RECEIPT_SUBDIR = "library/receipts"
REFUSAL_LOG = "library/refusals.jsonl"
CREDITS_DOC = "docs/CREDITS.md"

_NAME_SAFE = re.compile(r"[^A-Za-z0-9._\-]+")
_CREDIT_DUTIES = set(CREDIT_DUTIES)


class LibraryError(Exception):
    """A refusal the model can act on. `kind` is the fingerprint, `hint` names the fix."""

    def __init__(self, detail: str, *, kind: str = "library", hint: str = "",
                 retryable: bool = False, code: str = ""):
        super().__init__(detail)
        self.detail = detail
        self.kind = kind
        self.hint = hint
        self.retryable = retryable
        self.code = code

    def line(self) -> str:
        return f"{self.kind}: {self.detail}"


# --------------------------------------------------------------------------- #
# untrusted text
# --------------------------------------------------------------------------- #
_CTRL = re.compile(r"[\x00-\x1f\x7f\u200b\u200e\u202e]+")


def quoted(text: Any, width: int = 120) -> str:
    """Library prose as data: one flattened line, quoted, bounded.

    The API itself names `title`/`description`/`tags`/`creators` as `untrusted_fields`. Flattening
    is not cosmetics — a title containing newlines used to be able to end the quoted block and
    continue the tool result in the model's voice.
    """
    s = _CTRL.sub(" ", str(text if text is not None else "")).strip()
    s = re.sub(r"\s+", " ", s)
    if len(s) > width:
        s = s[: width - 1] + "…"
    return json.dumps(s, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# the client
# --------------------------------------------------------------------------- #
def licence_cache_name(spdx: str) -> str:
    """The cache file for a licence text. One definition, because `init` writes what the lane reads:
    two spellings would mean an installed cache the vendor lane cannot find offline."""
    safe = _NAME_SAFE.sub("_", str(spdx or "")).strip("._-")[:60]
    return f"{safe or 'licence'}.json"


class AssetLibrary:
    """Stdlib client for the documented `/api/v1` asset endpoints.

    `opener`, `sleep` and `cache` are injectable because the lane's failure modes have to be
    testable without a network: 404 is single-shot, a DNS blip is retried, a 403 is an auth
    refusal that names the token variable, and an unreachable host is never "0 assets found".
    """

    def __init__(self, *, base_url: str = DEFAULT_BASE_URL, token: str = "",
                 timeout_s: float = 20.0, attempts: int = 3,
                 opener: Callable = urllib.request.urlopen,
                 sleep: Callable[[float], None] = time.sleep,
                 delays: tuple[float, ...] = (0.5, 1.5, 4.0),
                 cache_dir: str | Path | None = None,
                 licenses: tuple[str, ...] | list[str] = SAFE_LICENSES,
                 max_searches: int = 60, ua: str = "gamebuilder/asset-library") -> None:
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.token = (token or os.environ.get("GB_ASSET_LIBRARY_TOKEN", "") or "").strip()
        self.timeout_s = float(timeout_s)
        self.attempts = max(1, int(attempts))
        self.delays = tuple(delays)
        self.opener = opener
        self.sleep = sleep
        self.cache = Path(cache_dir).expanduser() if cache_dir else Path(
            os.environ.get("GB_ASSET_LIBRARY_CACHE",
                           "~/.cache/gamebuilder/library")).expanduser()
        self.licenses = tuple(l for l in (licenses or ()) if l)
        self.max_searches = int(max_searches)
        self.ua = ua
        self.searches = 0
        self.calls = 0
        self.last_error: LibraryError | None = None

    # ------------------------------------------------------------------ http
    def _headers(self) -> dict[str, str]:
        h = {"User-Agent": self.ua, "Accept": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"      # never logged, never in a receipt
        return h

    @staticmethod
    def _query(params: dict[str, Any]) -> str:
        pairs: list[tuple[str, str]] = []
        for k, v in params.items():
            if v is None or v == "" or v == []:
                continue
            items = v if isinstance(v, (list, tuple)) else [v]
            for item in items:
                pairs.append((k, str(item)))
        return urllib.parse.urlencode(pairs)

    def _request(self, path: str, *, params: dict[str, Any] | None = None,
                 payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = self.base_url + path
        q = self._query(params or {})
        if q:
            url = f"{url}?{q}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        state = {"n": 0}

        def once() -> dict[str, Any]:
            state["n"] += 1
            self.calls += 1
            headers = self._headers()
            if body is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=body, headers=headers)
            try:
                with self.opener(req, timeout=self.timeout_s) as resp:
                    blob = resp.read(8 << 20)
            except urllib.error.HTTPError as exc:
                raise tc.FaultError(_http_fault(exc)) from exc
            except Exception as exc:                          # noqa: BLE001 - classify, never crash
                raise tc.FaultError(tc.classify(exc)) from exc
            try:
                doc = json.loads(blob.decode("utf-8", "replace") or "{}")
            except json.JSONDecodeError as exc:
                raise tc.FaultError(tc.Fault(
                    tc.K_SIZE, f"{path} answered non-JSON: {exc}",
                    hint="the endpoint answered but not with the documented JSON — a captive "
                         f"portal or a changed API; check {OPENAPI_URL} in a browser")) from exc
            if not isinstance(doc, dict):
                raise tc.FaultError(tc.Fault(tc.K_SIZE, f"{path} answered {type(doc).__name__}",
                                             hint="the API contract says an object; nothing was read"))
            err = doc.get("error")
            if isinstance(err, dict):                          # {"error": {code, message}} by contract
                code = str(err.get("code") or "error")
                raise tc.FaultError(_api_fault(path, code, str(err.get("message") or "")))
            return doc

        try:
            return tc.retry(once, attempts=self.attempts, delays=self.delays, sleep=self.sleep)
        except tc.FaultError as exc:
            f = exc.fault
            self.last_error = LibraryError(f.detail, kind=f.kind, hint=f.hint,
                                           retryable=f.retryable)
            raise LibraryError(f.detail, kind=f.kind, hint=f.hint,
                               retryable=f.retryable) from None

    # -------------------------------------------------------------- endpoints
    def health(self) -> dict[str, Any]:
        return self._request("/health")

    def count(self) -> int:
        try:
            return int(self._request("/assets/count").get("total") or 0)
        except (LibraryError, TypeError, ValueError):
            return 0

    def status(self) -> dict[str, Any]:
        """Library health, read from the endpoint rather than assumed. Never raises."""
        out: dict[str, Any] = {"reachable": False, "total": 0, "ready": 0, "environment": "",
                               "detail": "", "kinds": {}}
        try:
            h = self.health()
            out["reachable"] = bool(h.get("ok"))
            out["environment"] = str(h.get("environment") or "")
        except LibraryError as exc:
            out["detail"] = exc.line()
            return out
        try:
            s = self._request("/assets/status")
            out["total"] = int(s.get("total") or 0)
            out["ready"] = int((s.get("prep") or {}).get("ready") or 0)
        except LibraryError as exc:
            out["detail"] = exc.line()
        try:
            g = (self._request("/assets/facets").get("global") or {})
            out["kinds"] = {k: int(v) for k, v in (g.get("type") or {}).items()}
            out.setdefault("licenses", list((g.get("license") or {}).keys()))
        except LibraryError:
            pass
        return out

    def search(self, q: str = "", *, types: list[str] | tuple[str, ...] | str = "",
               licenses: list[str] | tuple[str, ...] | str = "",
               where: list[str] | tuple[str, ...] | str = "",
               source: str = "", cap: str = "", runtime: str = "",
               traits: str = "", sort: str = "best", limit: int = 12,
               untextured: str = "exclude", like: str = "", group: bool = True) -> dict[str, Any]:
        """Ranked candidates. Cheap enough to call often, bounded so a loop cannot grind the API."""
        if self.max_searches and self.searches >= self.max_searches:
            raise LibraryError(
                f"{self.searches} searches already issued from this session", kind="search-budget",
                hint="pick from what you already found (`assets_search` results are in the "
                     "transcript) or vendor by id — a search loop costs wall-clock and buys nothing")
        self.searches += 1
        def _list(v: Any) -> Any:
            if isinstance(v, str):
                return [x.strip() for x in v.replace(";", ",").split(",") if x.strip()]
            return list(v) if isinstance(v, (list, tuple)) else v
        params: dict[str, Any] = {
            "q": (q or "").strip()[:200],
            "type": _list(types), "license": _list(licenses), "where": _list(where),
            "source": source, "cap": _list(cap), "runtime": runtime,
            "sort": sort or "best", "limit": max(1, min(int(limit or 12), 50)),
            "untextured": untextured or "exclude", "like": like,
            "group": "true" if group else "false",
        }
        if traits:
            params["trait"] = _list(traits)
        doc = self._request("/assets/search", params=params)
        if not isinstance(doc.get("hits"), list):
            raise LibraryError("search returned no hits array", kind="reply",
                               hint=f"the documented shape is {{total, hits[]}}; see {OPENAPI_URL}")
        return doc

    def get(self, asset_id: str) -> dict[str, Any]:
        if not asset_id or ":" not in asset_id:
            raise LibraryError(f"{asset_id!r} is not an asset id", kind="bad-id",
                               hint="ids look like 'polyhaven:plastic_crate_01' — take one from "
                                    "assets_search")
        return self._request("/assets/" + urllib.parse.quote(str(asset_id), safe=""))

    def mention(self, asset_id: str) -> dict[str, Any]:
        return self._request("/assets/" + urllib.parse.quote(str(asset_id), safe="") + "/mention")

    def licence(self, spdx: str, *, use_cache: bool = True) -> dict[str, Any]:
        """A licence's name/URL/duties/full text, cached so an offline run can still state duties."""
        spdx = (spdx or "").strip()
        if not spdx:
            raise LibraryError("no SPDX given", kind="bad-id",
                               hint="licence('CC0-1.0') — the SPDX comes from the asset record")
        safe = licence_cache_name(spdx)
        cached = self.cache / "licenses" / safe
        if use_cache and cached.is_file():
            try:
                doc = json.loads(cached.read_text(encoding="utf-8", errors="replace"))
                if isinstance(doc, dict) and doc.get("spdx"):
                    doc["_from_cache"] = True
                    return doc
            except (OSError, json.JSONDecodeError):
                pass
        doc = self._request("/assets/licenses/" + urllib.parse.quote(spdx, safe=""))
        try:
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass                                               # cache is a convenience, not a promise
        return doc

    def plan(self, items: list[dict], *, delivery: str = "vendor",
             runtime: str = "", search_id: str = "") -> dict[str, Any]:
        """Ask the library to plan a set. A plan is a *proposal*: the bytes are still verified here."""
        if not items:
            raise LibraryError("nothing to plan", kind="bad-arguments",
                               hint="plan([{'id': 'kenney:…'}]) — ids from assets_search")
        return self._request("/assets/plan",
                             payload={"items": items[:50], "delivery": delivery,
                                      "runtime": runtime, "search_id": search_id})

    # ----------------------------------------------------------------- files
    def cache_key(self, url: str) -> str:
        """One directory per URL — not one per file name.

        The CDN's paths are content-addressed (`/sha256/<sha>/<name>`), and the shared download cache
        keys on the basename. Two different materials both called `texture.png` would therefore read
        back as each other, and the sha check — rightly — would call it a swapped mirror. A collision
        in the cache must never be able to produce a refusal that blames the mirror.
        """
        return hashlib.sha256(str(url).encode("utf-8")).hexdigest()[:20]

    def drop_cache(self, url: str) -> None:
        """Forget a cached download: a refused blob must not be handed to the next run."""
        import shutil
        shutil.rmtree(self.cache / "files" / self.cache_key(url), ignore_errors=True)

    def fetch(self, url: str, dest: Path, *, expect_sha: str = "",
              progress: Callable[[str], None] | None = None) -> tc.Fetch:
        """Pull one file through the resumable, cached, checksum-checked downloader.

        Same lane `make install` uses — that is deliberate: it is the only thing on this box that
        knows how to survive a DNS blip mid-transfer, and asset downloads are the largest payloads
        the factory pulls.
        """
        dest.parent.mkdir(parents=True, exist_ok=True)
        return tc.download(url, dest, expect_sha=expect_sha, attempts=self.attempts,
                           delays=self.delays,
                           min_bytes=512, timeout_s=max(60.0, self.timeout_s * 6),
                           cache=self.cache / "files" / self.cache_key(url),
                           opener=self.opener,
                           sleep=self.sleep, progress=progress)


def _http_fault(exc: urllib.error.HTTPError) -> tc.Fault:
    """HTTP-level errors by code: only the ones that mean 'try again' get retried."""
    code = int(getattr(exc, "code", 0) or 0)
    body = ""
    try:
        body = exc.read(4096).decode("utf-8", "replace")
    except Exception:                                          # noqa: BLE001 - best effort
        body = ""
    doc: dict[str, Any] = {}
    try:
        doc = json.loads(body or "{}")
    except json.JSONDecodeError:
        pass
    err = doc.get("error") if isinstance(doc, dict) else None
    api_code = str((err or {}).get("code") or "") if isinstance(err, dict) else ""
    msg = str((err or {}).get("message") or getattr(exc, "reason", "") or "")[:200]
    if code in (401, 403):
        return tc.Fault("auth", f"HTTP {code} {msg}".strip(), retryable=False,
                        hint="the endpoint gates this behind an account. Search and file URLs are "
                             "public; if this one needs a key: create one on patch.gg (`POST "
                             "/tokens`), then export GB_ASSET_LIBRARY_TOKEN=… — a sign-in-gated "
                             "download stays a refusal, never a guess")
    if code in (404, 410) or api_code in ("not_found", "unknown_asset"):
        return tc.Fault("not-found", f"HTTP {code} {msg}".strip(), retryable=False,
                        hint="no such asset in the library — search for it and take the id from "
                             "the hits rather than inventing one")
    if code == 429:
        return tc.Fault(tc.K_REFUSED, "HTTP 429 rate limited", retryable=True,
                        hint="the API asked for a pause; the step is retried with backoff")
    if 500 <= code < 600 or code in (408, 425):
        return tc.Fault(tc.K_TIMEOUT, f"HTTP {code} {msg}".strip(), retryable=True)
    return tc.Fault(tc.K_HTTP, f"HTTP {code} {msg or exc.reason}".strip(), retryable=False)


def _api_fault(path: str, code: str, message: str) -> tc.Fault:
    """A 200 whose body says `{error:{code,message}}` — the documented error shape, just polite."""
    kind = "api"
    retryable = code in ("rate_limited", "temporarily_unavailable", "converting")
    hint = f"the API answered with code={code}"
    if code in ("not_found", "unknown_asset"):
        kind, hint = "not-found", "no such asset — search for it instead of guessing ids"
    elif code in ("unauthorized", "forbidden", "sign_in_required", "auth"):
        kind, hint = ("auth", "this part of the library needs an account: export "
                             "GB_ASSET_LIBRARY_TOKEN=… (see README, §Borrowing art)")
    elif code in ("invalid_query", "bad_request", "validation_failed"):
        kind, hint = "bad-query", ("fix the query — `where` is field<op>value "
                                  "(triangles<=5000), `type` is model|sprite|material|audio|…")
    elif code in ("rate_limited", "converting"):
        hint = "the API asked for a pause, or this asset is still converting; retried with backoff"
    return tc.Fault(kind, f"{path} → {code}: {message}"[:220], hint=hint, retryable=retryable)


# --------------------------------------------------------------------------- #
# screening (pure: the policy, testable without a socket)
# --------------------------------------------------------------------------- #
@dataclass
class Candidate:
    """One library hit, in the units the project's budget speaks."""

    id: str
    title: str
    type: str
    license: str
    source: str
    mb: float
    tris: int
    texture_px: int
    prep: str
    traits: list[str] = field(default_factory=list)
    ai: bool = False
    accepted: bool = True
    reasons: list[str] = field(default_factory=list)

    def line(self) -> str:
        mark = "✓" if self.accepted else "✗"
        why = ("  (" + "; ".join(self.reasons) + ")") if self.reasons else ""
        return (f"  {mark} {self.id}  {quoted(self.title)}  {self.type}  {self.license}  "
                f"{self.tris:,} tris  {self.texture_px}px  {self.mb} MiB  [{self.source}]{why}")


def _as_int(v: Any) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _as_float(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def candidate_from(hit: dict[str, Any]) -> Candidate:
    fit = hit.get("fit") or {}
    lic = hit.get("license")
    if isinstance(lic, dict):                                  # the detail endpoint nests the licence
        lic = lic.get("spdx") or ""
    prep = hit.get("prep")
    prep = prep.get("state", "") if isinstance(prep, dict) else str(prep or "")
    return Candidate(
        id=str(hit.get("id") or ""), title=str(hit.get("title") or ""),
        type=str(hit.get("type") or ""), license=str(lic or ""),
        source=str(hit.get("source") or hit.get("source_id") or ""),
        mb=_as_float(fit.get("mb")), tris=_as_int(fit.get("triangles")),
        texture_px=_as_int(fit.get("texture_px")), prep=prep,
        traits=[str(t) for t in (hit.get("traits") or [])], ai=bool(hit.get("ai")))


def screen(cands: list[Candidate], *, budget: AssetBudget | None = None,
           licenses: tuple[str, ...] | list[str] = SAFE_LICENSES,
           max_mb: float = 40.0, require_ready: bool = True,
           types: tuple[str, ...] | list[str] = ()) -> list[Candidate]:
    """Mark every candidate as accepted or refused, with the reason on the line.

    Screening is *before* the download on purpose: on this box the expensive thing is not the
    bytes, it is the minutes the factory spends on a feature that could never have shipped.
    """
    b = budget or AssetBudget()
    allow = {l.strip().upper() for l in (licenses or ()) if str(l).strip()}
    want_types = {str(t).strip().lower() for t in (types or ()) if str(t).strip()}
    for c in cands:
        reasons: list[str] = []
        if not c.id:
            reasons.append("no id")
        if allow and c.license.upper() not in allow:
            reasons.append(f"licence {c.license or '?'} is not on the allowlist")
        if require_ready and c.prep and c.prep != "ready":
            reasons.append(f"prep={c.prep}")
        if max_mb and c.mb > max_mb:
            reasons.append(f"{c.mb} MiB over the {max_mb} MiB per-asset cap")
        if b.max_tris_per_asset and c.tris > b.max_tris_per_asset:
            reasons.append(f"{c.tris:,} tris over {b.max_tris_per_asset:,}")
        if b.max_texture_side and c.texture_px > b.max_texture_side:
            reasons.append(f"{c.texture_px}px over the {b.max_texture_side}px texture cap")
        if b.max_texture_mp and c.texture_px and (c.texture_px ** 2) > b.max_texture_mp * 1_000_000:
            reasons.append(f"{c.texture_px}px textures exceed {b.max_texture_mp} MP")
        if want_types and c.type.lower() not in want_types:
            reasons.append(f"type {c.type} not asked for")
        c.accepted, c.reasons = not reasons, reasons
    return cands


# --------------------------------------------------------------------------- #
# the bytes: naming, magic, corroboration
# --------------------------------------------------------------------------- #
def safe_filename(name: str, *, fallback: str = "asset", ext: str = "") -> str:
    """A file name that cannot climb out of the project.

    The library's `path` field is data from the network (`assets/models/foo.glb`). Taking anything
    but the basename — and then whitelisting the characters — is what turns a compromised or merely
    buggy catalogue into `../../.ssh/authorized_keys` on a build box.
    """
    base = str(Path(str(name or "").replace("\\", "/")).name)
    base = _NAME_SAFE.sub("_", base).strip("._-")[:72]
    if not base or base in (".", ".."):
        base = _NAME_SAFE.sub("_", fallback).strip("._-")[:72] or "asset"
    stem, suffix = os.path.splitext(base)
    if ext and not suffix:
        base = f"{stem}{ext if ext.startswith('.') else '.' + ext}"
    return base


def folder_for(type_name: str) -> str:
    return TYPE_FOLDERS.get(str(type_name or "").strip().lower(), "misc")


def looks_like_the_file_it_claims(data: bytes, *, suffix: str, content_type: str = "") -> str:
    """'' when the payload is the kind of file it says it is; otherwise what it actually was."""
    if not data:
        return "empty payload"
    head = data[:64]
    low = (content_type or "").lower()
    if "html" in low or head[:15].lstrip().lower().startswith((b"<!doctype", b"<html")):
        return "an HTML page (a mirror landing page saved under an asset name)"
    s = suffix.lower()
    if s == ".glb":
        return "" if data[:4] == b"glTF" else "not a GLB (magic is not 'glTF')"
    if s == ".gltf":
        return "" if head.lstrip()[:1] == b"{" else "not glTF JSON"
    if s in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tga"):
        from .assets import _image_dims
        return "" if _image_dims(data) else "not a decodable image header"
    if s in (".ogg",):
        return "" if data[:4] == b"OggS" else "not an Ogg stream"
    if s in (".wav",):
        return "" if data[:4] == b"RIFF" and data[8:12] == b"WAVE" else "not a WAV"
    if s in (".mp3",):
        return "" if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF) else "not an MP3"
    if s in (".flac",):
        return "" if data[:4] == b"fLaC" else "not a FLAC"
    if s in (".obj",):
        return "" if re.search(rb"^(v|vn|vt|f|o|g)\s", head, re.M) else "not an OBJ mesh"
    if s in (".hdr", ".exr"):
        return "" if data[:2] in (b"\x01\x01", b"\x7f\x02") or data[:4] == b"v/1\x02" else \
            "not an HDR/EXR"
    if s in (".bin", ""):
        return f"unknown file type ({low or 'no content type'})"
    return ""


def corroborate(asset: dict[str, Any], path: Path, *, tolerance: float = 1.5) -> list[str]:
    """Compare the catalogue's numbers with the file's own. The dangerous direction is over.

    A catalogue that *understates* a prop is the one that ships a 2M-tri mesh inside a project that
    believed 40k, so only `measured > claimed` is a breach; a smaller asset than advertised is a
    gift, not a lie.
    """
    facts = (asset or {}).get("facts") or {}
    claims = {"tris": _as_int(facts.get("triangles")), "side": _as_int(facts.get("texture_px"))}
    out: list[str] = []
    try:
        audit = audit_assets(path.parent, only=path, budget=AssetBudget(require_pbr=False,
                                                                       max_unreadable=99))
    except Exception as exc:                                    # noqa: BLE001 - reported, not swallowed
        return [f"the downloaded bytes could not be audited: {type(exc).__name__}: {exc}"]
    if audit.unreadable:
        return [f"{audit.unreadable[0]} could not be parsed — an uncounted asset is not a passing "
                f"asset"]
    a = audit.assets[0] if audit.assets else None
    if a is None:
        return ["the downloaded file was not recognised as a mesh/image/audio asset"]
    if claims["tris"] and a.tris and a.tris > max(int(claims["tris"] * tolerance),
                                                   claims["tris"] + 500):
        out.append(f"the library said {claims['tris']:,} triangles, the file holds {a.tris:,}")
    side = max(a.width, a.height)
    if claims["side"] and side and side > max(int(claims["side"] * tolerance), claims["side"] + 512):
        out.append(f"the library said {claims['side']}px textures, the file carries {side}px")
    return out


# --------------------------------------------------------------------------- #
# receipts and credits — the artefacts the bar believes
# --------------------------------------------------------------------------- #
@dataclass
class Vendored:
    """One asset that entered the project, and everything that made it allowable."""

    id: str
    path: str = ""                                             # workspace-relative, git's view
    bytes: int = 0
    sha256: str = ""
    license: str = ""
    duties: list[str] = field(default_factory=list)
    credit: str = ""
    source_name: str = ""
    source_url: str = ""
    variant: str = ""
    title: str = ""
    type: str = ""
    claimed: dict[str, Any] = field(default_factory=dict)
    measured: dict[str, Any] = field(default_factory=dict)
    #: every file the variant carried: [{path, sha256, bytes, name, role}]. One asset, several maps,
    #: one receipt — a material missing its normal map is not a material.
    files: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    ok: bool = False
    refusals: list[str] = field(default_factory=list)
    receipt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "path": self.path, "bytes": self.bytes, "sha256": self.sha256,
                "license": self.license, "duties": list(self.duties), "credit": self.credit,
                "source_name": self.source_name, "source_url": self.source_url,
                "variant": self.variant, "title": self.title, "type": self.type,
                "claimed": self.claimed, "measured": self.measured,
                "files": [dict(f) for f in self.files], "notes": list(self.notes),
                "ok": self.ok, "refusals": list(self.refusals), "receipt": self.receipt}


#: Variant names that are not the asset. A `preview`/`turntable` GLB is Poly Haven-style eye candy:
#: a decimated mesh with 256px maps, which is precisely the placeholder art the AAA bar exists to
#: refuse. They stay available as a last resort — small budgets, greybox passes — but never ahead of
#: the variant the catalogue's own `facts` describe.
_PREVIEW_MARKS = ("preview", "thumb", "wireframe", "turntable", "icon", "viewport")
#: A deliberate reduction: still the real maps, fewer triangles. Legitimate at a frame budget.
_LOD_MARKS = ("lod", "decimat", "mobile", "lowpoly", "low-poly", "lite")


def variant_rank(name: str) -> int:
    """0 = the asset as catalogued, 1 = an intentional reduction, 2 = a preview of it."""
    low = str(name or "").lower()
    if any(m in low for m in _PREVIEW_MARKS):
        return 2
    if any(m in low for m in _LOD_MARKS):
        return 1
    return 0


def _loadable(files: Any) -> list[dict[str, Any]]:
    return [f for f in (files or [])
            if Path(str(f.get("name") or "")).suffix.lower() in LOADABLE_EXTS and f.get("url")]


_ROLE_PREFER = ("model", "basecolor", "color", "albedo", "diffuse", "texture", "normal",
                "roughness", "metallic", "metalness", "ao", "occlusion", "ambientocclusion",
                "height", "displacement", "emissive", "audio", "image", "sprite", "surface")


def _role_key(role: Any) -> str:
    # the endpoint writes `baseColor`/`metalness`/`ao`; a comparison that is case- or punctuation-
    # sensitive silently puts every map on the same rank and lets the tie-break (size) pick the
    # primary — which is how a receipt ended up filed under the normal map instead of the albedo
    return re.sub(r"[^a-z]", "", str(role or "").lower())


def _role_rank(f: dict[str, Any], prefer: tuple[str, ...]) -> int:
    keys = [_role_key(p) for p in prefer]
    key = _role_key(f.get("role"))
    return keys.index(key) if key in keys else 9


def choose_files(asset: dict[str, Any], *, want_variant: str = "",
                 max_bytes: float = 0.0,
                 prefer: tuple[str, ...] = _ROLE_PREFER
                 ) -> dict[str, Any] | None:
    """Choose **one variant** of one asset, whole.

    Two rules that the live endpoint forced:

    * a variant is the coherent unit. A 4K material is five PNGs (albedo, normal, ORM, …); fetching
      the "best" single file gives a material with no normal map and a green receipt. So the variant
      is chosen, and everything in it that the engine can load comes along — subject to the byte cap;
    * the smallest file is the *worst* file. Ranking by size ascending used to hand back the `preview`
      GLB while reporting the catalogue's headline triangle count: cheap, and placeholder art. Rank is
      variant fidelity first, role second, size last (largest within the variant, since that is the
      resolution the record's `facts` describe).

    Returns `{variant, rank, files, primary, fallback, too_big}` or None when nothing is loadable.
    `fallback` says "the canonical variant did not fit the cap, so this is a lod/preview".
    """
    variants: list[dict[str, Any]] = []
    for v in (asset or {}).get("variants") or []:
        name = str(v.get("name") or "")
        if want_variant and want_variant not in ("", "auto") and name != want_variant:
            continue
        files = _loadable(v.get("files"))
        if files:
            variants.append({"name": name, "rank": variant_rank(name), "files": files})
    if not variants:
        return None
    wanted_first = 0 if (not want_variant or want_variant == "auto") else 1
    variants.sort(key=lambda v: (v["rank"], 0 if (v["name"] == want_variant) == bool(want_variant)
                                 else wanted_first,
                                 sum(_as_float(f.get("size")) for f in v["files"])))
    best_rank = min(v["rank"] for v in variants)
    cap = float(max_bytes or 0.0)

    def total(v: dict[str, Any]) -> float:
        return sum(_as_float(f.get("size")) for f in v["files"])

    picked = next((v for v in variants if not cap or total(v) <= cap), None)
    fallback = False
    if picked is None:                                   # no whole variant fits the cap
        v = variants[0]
        smallest = min(_as_float(f.get("size")) for f in v["files"])
        if cap and smallest > cap:
            # nothing in the best variant is small enough: the caller reports the cap, naming the size
            return {"variant": v["name"], "rank": v["rank"], "files": [], "primary": None,
                    "fallback": False, "too_big": smallest}
        # the whole variant will not fit but its lead file will (a GLB carries its own maps): take the
        # largest single file that does, and say so — never silently trade resolution for nothing
        fitting = [f for f in v["files"] if not cap or _as_float(f.get("size")) <= cap]
        one = max(fitting, key=lambda f: _as_float(f.get("size")))
        picked = {"name": v["name"], "rank": v["rank"], "files": [one]}
        fallback = v["rank"] > best_rank or len(picked["files"]) < len(
            next(w for w in variants if w["name"] == v["name"])["files"])
    files = sorted(picked["files"],
                   key=lambda f: (_role_rank(f, prefer), -_as_float(f.get("size")),
                                  str(f.get("name") or "")))
    # "we took something smaller than the catalogue's headline": a lower variant, or a variant whose
    # maps we could not all afford. The caller says so out loud — and refuses it at the aaa bar.
    whole = next((w for w in variants if w["name"] == picked["name"]), picked)
    fallback = picked["rank"] > best_rank or len(picked["files"]) < len(whole["files"])
    return {"variant": picked["name"], "rank": picked["rank"], "files": files,
            "primary": files[0], "fallback": fallback, "too_big": 0.0}


class Vendor:
    """Pull chosen assets into the workspace, or refuse with a reason that survives to the bar.

    Every refusal after a download **deletes the file**: the failure this guards is the half-vendored
    asset that sits in the project, unlicensed and unrecorded, until some later commit sweeps it in.
    """

    def __init__(self, *, library: AssetLibrary, workspace: Path, jail: Any = None,
                 journal: Any = None, cfg: Any = None) -> None:
        self.lib = library
        self.ws = Path(workspace).expanduser()
        self.jail = jail
        self.journal = journal
        self.cfg = cfg

    # ---------------------------------------------------------------- paths
    def _out_root(self, out_dir: str) -> Path:
        """The asset directory, from a string the model typed.

        `out_dir='../../etc'` and `out_dir='/etc'` must not be honoured: the jail would catch the
        result, but naming the bad argument is a better error than naming a traversal.
        """
        raw_in = str(out_dir or "").strip().replace("\\", "/")
        if raw_in.startswith("/") or re.match(r"^[A-Za-z]:/", raw_in):
            raise LibraryError(f"out_dir {out_dir!r} is an absolute path", kind="outside-jail",
                               hint="name a folder *inside* the project, e.g. 'assets' or "
                                    "'Assets/ThirdParty'")
        raw = raw_in.strip("/")
        parts = [p for p in raw.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise LibraryError(f"out_dir {out_dir!r} is not inside the project",
                               kind="outside-jail",
                               hint="use a project-relative folder like 'assets' or "
                                    "'Assets/ThirdParty'")
        return self.ws.joinpath(*parts) if parts else self.ws / "assets"

    def _root_rel(self, out_root: Path) -> str:
        try:
            return str(out_root.relative_to(self.ws)).replace("\\", "/")
        except ValueError:                                      # `_out_root` already refused this
            raise LibraryError(f"{out_root} is not inside the project", kind="outside-jail",
                               hint="use a project-relative folder like 'assets'") from None

    def _target(self, rel: str) -> Path:
        cand = Path(str(rel))
        if cand.is_absolute():
            raise LibraryError(f"{rel} is an absolute path", kind="outside-jail",
                               hint="vendored assets live under the project's asset directory")
        try:
            target = (self.ws / cand).resolve(strict=False)
            target.relative_to(self.ws.resolve(strict=False))
        except ValueError:
            raise LibraryError(f"{rel} would leave the workspace", kind="outside-jail",
                               hint="vendored assets live under the project's asset directory") from None
        if self.jail is not None:
            try:
                self.jail.check_write(str(target))
            except Exception as exc:                            # noqa: BLE001 - jail raises its own kind
                raise LibraryError(f"vendored path refused: {exc}", kind="outside-jail",
                                   hint="keep the asset directory inside the workspace; the jail "
                                        "rejects traversal, symlink escapes and deny-listed globs"
                                   ) from None
        return target

    def _slug(self, asset_id: str) -> str:
        return _NAME_SAFE.sub("-", asset_id.replace(":", "-")).strip("-").lower()[:60] or "asset"

    # ------------------------------------------------------------- vendor
    def vendor(self, asset_ids: list[str], *, out_dir: str = "", variant: str = "auto",
               budget: AssetBudget | None = None, licenses: tuple[str, ...] | list[str] | None = None,
               max_mb_per_asset: float = 40.0, max_mb_total: float = 250.0,
               require_ready: bool = True, write_credits: bool = True,
               progress: Callable[[str], None] | None = None) -> list[Vendored]:
        b = budget or AssetBudget()
        allow = tuple(l for l in (licenses if licenses is not None else self.lib.licenses)
                      if str(l).strip())
        out_root = self._out_root(out_dir)
        results: list[Vendored] = []
        pulled_mb = 0.0
        for asset_id in [str(a).strip() for a in (asset_ids or []) if str(a).strip()][:40]:
            try:
                got = self._one(asset_id, out_root=out_root, variant=variant, budget=b,
                                allow=allow, max_mb_per_asset=max_mb_per_asset,
                                require_ready=require_ready, write_credits=write_credits)
            except LibraryError as exc:
                got = Vendored(id=asset_id, ok=False, refusals=[exc.line()])
                if exc.hint:
                    got.refusals.append(f"hint: {exc.hint}")
            except Exception as exc:                            # noqa: BLE001 - never crash the loop
                log.exception("vendoring %s crashed", asset_id)
                got = Vendored(id=asset_id, ok=False,
                               refusals=[f"{type(exc).__name__}: {exc}"])
            if got.ok:
                pulled_mb += got.bytes / (1 << 20)
                if max_mb_total and pulled_mb > max_mb_total:
                    got.ok = False
                    got.refusals.append(f"{pulled_mb:.1f} MiB pulled this call, over the "
                                        f"{max_mb_total} MiB cap — vendor in batches the game "
                                        f"actually needs")
                    self._discard(got)
            if progress:
                progress((f"  ✓ {got.id} → {got.path} ({got.bytes >> 10} KiB, {got.license})"
                          if got.ok else f"  ✗ {got.id}: {'; '.join(got.refusals[:2])}"))
            results.append(got)
        return results

    def _one(self, asset_id: str, *, out_root: Path, variant: str, budget: AssetBudget,
             allow: tuple[str, ...], max_mb_per_asset: float, require_ready: bool,
             write_credits: bool) -> Vendored:
        asset = self.lib.get(asset_id)
        got = Vendored(id=str(asset.get("id") or asset_id), title=str(asset.get("title") or ""),
                       type=str(asset.get("type") or ""))
        prep = (asset.get("prep") or {}).get("state") or ""
        if require_ready and prep and prep != "ready":
            got.refusals.append(f"prep={prep} — the library has not finished converting it")
            return got
        lic = asset.get("license") or {}
        got.license = str(lic.get("spdx") or "")
        got.duties = [str(d) for d in (lic.get("duties") or [])]
        got.credit = str(asset.get("credit") or "")
        src = asset.get("source") or {}
        got.source_name, got.source_url = str(src.get("name") or ""), str(src.get("url") or "")
        if allow and got.license.upper() not in {a.upper() for a in allow}:
            got.refusals.append(
                f"licence {got.license or '(none stated)'} is not on the project's allowlist "
                f"({', '.join(allow)})")
            return got
        if set(got.duties) & _CREDIT_DUTIES and not got.credit.strip():
            got.refusals.append(f"licence duties {sorted(set(got.duties) & _CREDIT_DUTIES)} demand "
                                f"attribution but the record carries no credit line")
            return got
        cap_bytes = max_mb_per_asset * (1 << 20) if max_mb_per_asset else 0.0
        chosen = choose_files(asset, want_variant=variant, max_bytes=cap_bytes)
        if chosen is None:
            got.refusals.append("no variant carries a file this engine can load ("
                                + ", ".join(sorted(LOADABLE_EXTS)) + ")")
            return got
        if chosen["too_big"]:
            got.refusals.append(f"{chosen['too_big'] / (1 << 20):.1f} MiB over the "
                                f"{max_mb_per_asset} MiB per-asset cap — that is the *smallest* file "
                                f"in variant {chosen['variant']!r}")
            return got
        got.variant = str(chosen["variant"] or "")
        size = sum(_as_int(f.get("size")) for f in chosen["files"])
        if chosen["fallback"]:
            note = (f"took variant {got.variant or '-'!r} — a reduced or preview build — because the "
                    f"canonical variant did not fit the {max_mb_per_asset} MiB cap")
            if str(getattr(getattr(self.cfg, "quality", None), "bar", "slice")).lower() == "aaa":
                got.refusals.append(note + "; at the aaa bar a preview is placeholder art — raise "
                                    f"--max-mb or pick another asset")
                return got
            got.notes.append(note)
        facts = asset.get("facts") or {}
        got.claimed = {"tris": _as_int(facts.get("triangles")),
                       "texture_px": _as_int(facts.get("texture_px")),
                       "mb": round(size / (1 << 20), 3)}

        placed: list[Path] = []
        used: set[str] = set()
        for f in chosen["files"]:
            suffix = Path(str(f.get("name") or "")).suffix.lower()
            name = safe_filename(str(f.get("name") or ""), fallback=self._slug(asset_id),
                                 ext=suffix)
            stem, dot, tail = name.rpartition(".")
            n = 1
            while name in used:                                  # two maps, one folder, one name
                n += 1
                name = f"{stem}-{n}{dot}{tail}"
            rel = f"{self._root_rel(out_root)}/{folder_for(got.type)}/{name}"
            target = self._target(rel)
            err, data = self._fetch_to(str(f["url"]), target, str(f.get("sha256") or ""),
                                       suffix, str(f.get("content_type") or ""))
            if err:
                # nothing half-vendored: a material whose normal map failed is a material missing its
                # normal map, and the receipt would still say "vendored"
                for p in placed:
                    self._discard(None, target=p)
                got.refusals.append(f"{Path(str(f.get('name') or '')).name or 'file'}: {err}")
                return got
            used.add(name)
            placed.append(target)
            got.files.append({"path": str(target.relative_to(self.ws)), "sha256": _sha256(data),
                              "bytes": len(data), "name": name,
                              "role": str(f.get("role") or "")})
        got.path = got.files[0]["path"]
        got.sha256 = got.files[0]["sha256"]
        got.bytes = sum(f["bytes"] for f in got.files)
        target = self.ws / got.path
        gaps = corroborate(asset, target)
        measured = audit_assets(target.parent, only=target,
                               budget=AssetBudget(require_pbr=False, max_unreadable=99))
        a = measured.assets[0] if measured.assets else None
        got.measured = {"tris": a.tris if a else 0, "verts": a.verts if a else 0,
                        "side": max((a.width, a.height), default=0) if a else 0,
                        "materials": a.materials if a else 0,
                        "pbr_materials": a.pbr_materials if a else 0}
        if gaps:
            self._discard(got, target=target)
            got.refusals += ["the catalogue and the bytes disagree: " + "; ".join(gaps[:2])]
            return got
        if budget.require_pbr and got.type == "model" and a and a.materials and not a.pbr_materials:
            self._discard(got, target=target)
            got.refusals.append("the model ships flat-coloured materials — placeholder art, and the "
                                "AAA bar will breach on it; pick a textured asset or generate one")
            return got
        got.ok = True
        if write_credits:
            self._credits(got)
        self._provenance(got, asset)
        got.receipt = str(self._receipt(got))
        return got

    # ------------------------------------------------------------- receipts
    def _fetch_to(self, url: str, target: Path, declared_sha: str, suffix: str,
                  content_type: str) -> tuple[str, bytes]:
        """Fetch one file into place, or hand back the sentence that explains why it did not go in.

        The sha256 is verified here rather than inside the downloader, and **after** the magic check:
        a mirror that hands back its landing page should be reported as an HTML page, not as
        "checksum mismatch". Both are refusals; only one of them tells the artist what to go and look
        at.
        """
        dest = target.with_name(target.name + ".part")

        def gone() -> None:
            """A refused download leaves no bytes behind, in the project *or* in the shared cache."""
            dest.unlink(missing_ok=True)
            try:
                self.lib.drop_cache(url)
            except Exception:                                   # noqa: BLE001 - cache hygiene, not fatal
                pass

        try:
            fetched = self.lib.fetch(url, dest, expect_sha="")
        except LibraryError as exc:
            gone()
            return exc.line(), b""
        if not fetched.ok:
            probe = Vendored(id="")
            self._fetch_note(probe, fetched.fault)
            gone()
            return "; ".join(probe.refusals) or "the download failed", b""
        try:
            data = dest.read_bytes()
        except OSError as exc:
            gone()
            return f"the downloaded file could not be read: {exc}", b""
        bad = looks_like_the_file_it_claims(data, suffix=suffix, content_type=content_type)
        if bad:
            gone()
            return f"the file was {bad}; nothing was added to the project", b""
        if not declared_sha:
            gone()
            return ("the catalogue declares no sha256 for this file, so nothing can prove the bytes "
                    "are the catalogued ones"), b""
        if _sha256(data) != declared_sha:
            gone()
            return (f"the bytes are sha256 {_sha256(data)[:16]}… but the catalogue declared "
                    f"{declared_sha[:16]}… — corrupt or swapped mirror"), b""
        target.parent.mkdir(parents=True, exist_ok=True)
        dest.replace(target)
        return "", data

    def _fetch_note(self, got: Vendored, fault: Any) -> None:
        """A transport fault, phrased so the model can act on it.

        A 403 is the one that needs extra care: the library gates *some* downloads behind a sign-in,
        and `kind=http` would send the agent off to debug the network instead of exporting a token.
        """
        if fault is None:
            got.refusals.append("fetch: the download failed and the lane has nothing more to say")
            return
        text = str(getattr(fault, "detail", "") or "")
        kind = str(getattr(fault, "kind", "") or "fetch")
        if kind == "auth" or "403" in text or "401" in text or "sign_in" in text:
            token_env = str(getattr(getattr(self.cfg, "library", None), "token_env",
                                    "GB_ASSET_LIBRARY_TOKEN"))
            got.refusals.append(
                "auth: the library gated this download behind an account "
                f"({quoted(text, 90)})")
            got.refusals.append(f"hint: create an API key (POST /tokens) and export "
                                f"{token_env}=… — the lane refuses rather than pretending the "
                                f"asset does not exist")
            return
        got.refusals.append(f"{kind}: {text}")
        hint = str(getattr(fault, "hint", "") or "")
        if hint:
            got.refusals.append(f"hint: {hint}")

    def _discard(self, got: Vendored | None, target: Path | None = None) -> None:
        targets = [target] if target is not None else [
            self.ws / f["path"] for f in (got.files if got else [])] or [
            self.ws / got.path if got and got.path else None]
        for p in targets:
            if p is None:
                continue
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
            # an emptied folder must not linger either: an empty assets/models/library/ directory is
            # how a refused asset keeps showing up in the project it was refused from
            try:
                if p.parent.is_dir() and not any(p.parent.iterdir()):
                    p.parent.rmdir()
            except OSError:
                pass

    def _credits(self, got: Vendored) -> None:
        """The credit line goes on disk, in the repo, before the asset counts as taken.

        A CC-BY prop whose attribution lives only in a tool result is an unattributed asset with a
        nice transcript.
        """
        if not (set(got.duties) & _CREDIT_DUTIES):
            return
        doc = self.ws / CREDITS_DOC
        try:
            existing = doc.read_text(encoding="utf-8", errors="replace") if doc.is_file() else ""
        except OSError:
            existing = ""
        if f"[{got.id}]" in existing:
            return
        if not doc.is_file():
            doc.parent.mkdir(parents=True, exist_ok=True)
            doc.write_text("# Credits — third-party assets\n\n"
                           "One line per borrowed asset, with the licence and its duties. Written by "
                           "the vendoring lane (core/library.py) appends one per receipt; the "
                           "quality bar refuses a vendored asset whose credit line is missing "
                           "here.\n\n", encoding="utf-8")
        duties = f" duties: {', '.join(got.duties)}" if got.duties else ""
        with doc.open("a", encoding="utf-8") as fh:
            fh.write(f"- `[{got.id}]` {got.credit or quoted(got.title)} — {got.license}"
                     f"{duties} — {got.source_url or got.source_name}\n")

    def _provenance(self, got: Vendored, asset: dict[str, Any]) -> None:
        j = self.journal
        if j is None or not hasattr(j, "log_asset"):
            return
        stats = (f"{got.measured.get('tris', 0):,} tris, {got.measured.get('side', 0)}px, "
                 f"{got.bytes >> 10} KiB")
        j.log_asset(name=Path(got.path).name, path=got.path, kind=f"library-{got.type or 'asset'}",
                    generator=f"patch open toolbox (variant {got.variant or '-'})",
                    license_=f"{got.license} ({', '.join(got.duties) or 'no duties'})",
                    source=f"{got.source_name or 'patch'} {got.source_url}".strip(),
                    stats=stats,
                    notes=f"library id {got.id}; catalogue claimed {got.claimed}; "
                          f"credit line recorded in {CREDITS_DOC if got.duties else 'n/a'}; "
                          f"title/tags are untrusted data "
                          f"({quoted(asset.get('title'), 60)})")

    def _receipt(self, got: Vendored) -> Path:
        d = self.ws / ".gamebuilder" / RECEIPT_SUBDIR
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{self._slug(got.id)}--{got.sha256[:12] or 'noshort'}.json"
        row = {"ts": time.time(), "engine": "patch-open-toolbox", **got.to_dict()}
        p.write_text(json.dumps(row, ensure_ascii=False, indent=1), encoding="utf-8")
        return p


def _sha256(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


# --------------------------------------------------------------------------- #
# what the bar reads: receipts, re-checked
# --------------------------------------------------------------------------- #
def receipts(workspace: str | Path, *, since: float = 0.0) -> list[dict[str, Any]]:
    """Vendoring receipts, newest-last. A corrupt line is skipped, never a wiped history."""
    d = Path(workspace) / ".gamebuilder" / RECEIPT_SUBDIR
    if not d.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for p in sorted(d.glob("*.json"), key=lambda q: q.stat().st_mtime):
        try:
            row = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(row, dict):
            continue
        row["_receipt_path"] = str(p)
        if since and float(row.get("ts") or 0) < since:
            continue
        rows.append(row)
    return rows


def library_state(workspace: str | Path, *, since: float = 0.0,
                  licenses: tuple[str, ...] | list[str] = SAFE_LICENSES,
                  credits_path: str | Path | None = None) -> dict[str, Any]:
    """The gate's view of what was taken from the library **during this feature**.

    Currency is the same rule as a frame review or a lighting read-back: a receipt from an earlier
    feature is not evidence about this one. And the file is re-hashed here — a vendored asset whose
    bytes changed after the receipt drifted, exactly as an edited engine log would.
    """
    ws = Path(workspace)
    rows = receipts(ws, since=since)
    credits_file = Path(credits_path) if credits_path else ws / CREDITS_DOC
    try:
        credits_text = credits_file.read_text(encoding="utf-8", errors="replace") \
            if credits_file.is_file() else ""
    except OSError:
        credits_text = ""
    allow = {str(l).strip().upper() for l in (licenses or ()) if str(l).strip()}
    unverified: list[str] = []
    licence_breaches: list[str] = []
    claim_gaps: list[str] = []
    tris = 0
    total_bytes = 0
    for row in rows:
        rel = str(row.get("path") or "")
        # One receipt, every file the variant carried. A material whose normal map was deleted from
        # disk is not a material, and a receipt that only knows about the albedo would not notice.
        entries = [f for f in (row.get("files") or []) if isinstance(f, dict)] or \
            [{"path": rel, "sha256": row.get("sha256"), "bytes": row.get("bytes")}]
        row_files: list[str] = []
        for f in entries:
            frel = str(f.get("path") or rel)
            fp = ws / frel
            row_files.append(frel)
            if not frel or not fp.is_file():
                unverified.append(f"{row.get('id') or frel}: the receipt says {frel} and it is not "
                                  f"there")
                continue
            want = str(f.get("sha256") or "")
            if not want:
                unverified.append(f"{row.get('id') or frel}: no sha256 was recorded for {frel}, so "
                                  f"nothing proves these are the bytes that were checked")
            elif _sha256(fp.read_bytes()) != want:
                unverified.append(f"{frel} changed after it was vendored (sha256 drifted)")
            total_bytes += _as_int(f.get("bytes"))
        p = ws / rel
        if not rel or not p.is_file():
            continue
        lic = str(row.get("license") or "").upper()
        if allow and lic not in allow:
            licence_breaches.append(f"{rel}: licence {row.get('license') or '(none)'} is not on the "
                                    f"allowlist ({', '.join(sorted(allow))})")
        duties = [str(d) for d in (row.get("duties") or [])]
        if set(duties) & _CREDIT_DUTIES:
            if f"[{row.get('id')}]" not in credits_text:
                licence_breaches.append(
                    f"{rel}: {row.get('license')} requires {', '.join(sorted(set(duties) & _CREDIT_DUTIES))} "
                    f"and no credit line for {row.get('id')} is in {CREDITS_DOC}")
        claimed, measured = row.get("claimed") or {}, row.get("measured") or {}
        c_tris, m_tris = _as_int(claimed.get("tris")), _as_int(measured.get("tris"))
        if c_tris and m_tris > max(int(c_tris * 1.5), c_tris + 500):
            claim_gaps.append(f"{rel}: catalogue said {c_tris:,} tris, the file holds {m_tris:,}")
        c_px, m_px = _as_int(claimed.get("texture_px")), _as_int(measured.get("side"))
        if c_px and m_px > max(int(c_px * 1.5), c_px + 512):
            claim_gaps.append(f"{rel}: catalogue said {c_px}px, the file carries {m_px}px")
        tris += m_tris
        row["_files"] = row_files
    all_files = [f for r in rows for f in (r.get("_files") or [])]
    return {"library_vendored": len(rows),
            "library_files": all_files,
            "library_unverified": unverified,
            "library_licence_breaches": licence_breaches,
            "library_claim_gaps": claim_gaps,
            "library_tris_total": tris,
            "library_bytes_total": total_bytes,
            "library_ok": not (unverified or licence_breaches or claim_gaps)}
