"""`tests/fakes/patch_api.py` — the open asset toolbox's API, as a contract, not a convenience mock.

The lane under test talks to a real published API (`https://patch.gg/api/v1/openapi.json`); the
shapes and behaviours here were captured from the live endpoint on this box, 2026-11-14, and mirror
its habits *including the ones that hurt*, because those are what the vendor lane must survive:

* errors are `{"error": {code, message}}` on a 404/403, and a sign-in-gated file answers 403 with
  `code: sign_in_required` rather than 404 — the difference between "no such asset" and "get a key";
* the CDN is content-addressed: the file URL embeds the sha256 and the record declares it, so a
  mismatch is corruption or a swapped mirror, never a rounding error;
* a mirror can 200-return its own HTML landing page under a `.glb` name;
* and a catalogue can simply be wrong about the triangles in the file it points at. That is the
  failure the budget gate exists for, so the fake lets a test make the claim and the bytes disagree.

Change a behaviour here only when the real service does it, and never let the fake let a broken
lane pass.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
import threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

HTML_LANDING_PAGE = (b"<!DOCTYPE html><html><head><title>Patch toolbox</title></head><body>"
                     + b"<h1>Sign in to download</h1>" + b"<p>" + b"x" * 600 + b"</p></body></html>")

GLTF_TRIANGLES = 4


def make_glb(triangles: int = 900, *, materials: list[dict] | None = None,
             textured: bool = True) -> bytes:
    """A GLB whose accessor table states exactly `triangles`, built to the container spec."""
    index_count = max(triangles * 3, 3)
    position_count = max(index_count, 3)
    bin_blob = bytes(index_count * 4 + position_count * 12)
    textured_materials = [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0},
                                                     "metallicFactor": 0.1,
                                                     "roughnessFactor": 0.5},
                           "normalTexture": {"index": 1}}]
    flat_materials = [{"pbrMetallicRoughness": {}}]      # a factor-only material: placeholder art
    doc: dict[str, Any] = {
        "accessors": [{"count": index_count, "type": "SCALAR", "componentType": 5123},
                      {"count": position_count, "type": "VEC3", "componentType": 5126}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(bin_blob)}],
        "buffers": [{"byteLength": len(bin_blob)}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 1}, "indices": 0,
                                    "material": 0 if materials else None,
                                    "mode": GLTF_TRIANGLES}]}],
        "materials": (materials if materials is not None else
                      (textured_materials if textured else flat_materials)),
    }
    json_chunk = json.dumps(doc).encode("utf-8")
    json_chunk += b" " * (-len(json_chunk) % 4)

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack("<I4s", len(body), tag) + body

    payload = chunk(b"JSON", json_chunk) + (chunk(b"BIN", bin_blob) if bin_blob else b"")
    return b"glTF" + struct.pack("<II", 2, 12 + len(payload)) + payload


def png(width: int = 256, height: int = 256) -> bytes:
    import zlib
    ihdr = struct.pack(">II", width, height) + bytes([8, 6, 0, 0, 0])

    def chunk(tag: bytes, body: bytes) -> bytes:
        return (struct.pack(">I", len(body)) + tag + body
                + struct.pack(">I", zlib.crc32(tag + body)))

    # A real texture carries pixel data. A header-only stub is 41 bytes and trips the downloader's
    # "that is an error page, not an archive" floor, i.e. the fake would fail lanes that were fine;
    # zeros compress to almost nothing, so a 512px map is still ~1 KiB on the wire.
    raw = b"\x00" * (height * (width * 4 + 1))
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 6))
    out += chunk(b"tEXt", b"Comment\0" + b"x" * max(0, 700 - len(out)))
    return out + chunk(b"IEND", b"")


def sha256_of(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def asset(asset_id: str, *, title: str = "Crate", type: str = "model",
          license: str = "CC0-1.0", name: str = "CC0 1.0 Universal",
          duties: list[str] | tuple[str, ...] = (), credit: str = "",
          source: str = "Kenney", source_url: str = "https://kenney.nl",
          claimed_tris: int = 900, texture_px: int = 512, mb: float = 0.4,
          prep: str = "ready", traits: list[str] | None = None, ai: bool = False,
          blob: bytes | None = None, declared_sha: str | None = None,
          untextured: bool = False, tags: list[str] | None = None,
          maps: list[dict[str, Any]] | None = None,
          preview: bytes | None = None, lod: bytes | None = None,
          fail_file: str = "") -> dict[str, Any]:
    """One catalogue record + its bytes. `claimed_tris` and the blob are independent on purpose:
    that is the axis where a catalogue lies, and the lane has to notice.

    `maps` adds sibling files to the canonical variant (a real material is albedo + normal + ORM, so
    a lane that fetches "the best file" rather than the variant is testing wrong), `preview`/`lod`
    add lower-fidelity variants, and `fail_file` makes the CDN 502 on one named file so a test can
    check that a half-fetched asset is removed rather than kept.
    """
    blob = blob if blob is not None else make_glb(claimed_tris, textured=not untextured)
    _EXT = {"model": ".glb", "sprite": ".png", "material": ".png", "texture": ".png",
            "hdri": ".hdr", "audio": ".wav", "music": ".wav", "shader": ".glsl"}
    fname = f"{asset_id.split(':')[-1].replace('/', '_')}" + _EXT.get(type, ".bin")
    return {
        "id": asset_id, "title": title, "type": type, "license": license, "license_name": name,
        "duties": list(duties), "credit": credit, "source": source, "source_url": source_url,
        "claimed_tris": claimed_tris, "texture_px": texture_px, "mb": mb, "prep": prep,
        "traits": traits if traits is not None else (["pbr"] if not untextured else ["untextured"]),
        "ai": ai, "tags": tags or ["crate", "prop"],
        "blob": blob, "file_name": fname,
        "declared_sha": declared_sha if declared_sha is not None else sha256_of(blob),
        "maps": list(maps or []), "preview": preview, "lod": lod, "fail_file": fail_file,
        # per-asset switches, so one server can serve several failure modes at once
        "sign_in": False, "html": False, "not_found": False, "no_variant": False,
    }


def served_files(rec: dict[str, Any]) -> list[dict[str, Any]]:
    """Every file the stub will serve for this record: `{variant,name,role,blob,sha,ctype}`.

    One source for both the API's `variants[].files[]` and the CDN's routing, so the record can never
    describe a file the server would not hand over (or hide one it would).
    """
    stem = Path(str(rec["file_name"]))
    ext = stem.suffix or (".glb" if rec["type"] == "model" else ".png" if rec["type"] != "audio"
                          else ".wav")
    ctype = ("model/gltf-binary" if rec["type"] == "model" else
             "image/png" if rec["type"] in ("sprite", "texture", "material") else
             "audio/x-wav" if rec["type"] == "audio" else "application/octet-stream")
    role = ("model" if rec["type"] == "model" else "image" if rec["type"] == "sprite" else
            "audio" if rec["type"] == "audio" else
            "baseColor" if rec["type"] in ("material", "texture") else "texture")
    out = [{"variant": "web", "name": rec["file_name"], "role": role, "blob": rec["blob"],
            "sha": rec["declared_sha"], "ctype": ctype}]
    for m in rec.get("maps") or []:
        out.append({"variant": "web", "name": m["name"], "role": m.get("role", "texture"),
                    "blob": m["blob"], "sha": m.get("sha", sha256_of(m["blob"])),
                    "ctype": m.get("ctype", "image/png")})
    if rec.get("preview"):
        out.append({"variant": "preview", "name": f"{stem.stem}_preview{ext}", "role": role,
                    "blob": rec["preview"], "sha": sha256_of(rec["preview"]), "ctype": ctype})
    if rec.get("lod"):
        out.append({"variant": "web-lod1", "name": f"{stem.stem}_lod1{ext}", "role": role,
                    "blob": rec["lod"], "sha": sha256_of(rec["lod"]), "ctype": ctype})
    return out


def hit(rec: dict[str, Any]) -> dict[str, Any]:
    """The search-hit shape, as the endpoint returns it (public: tests screen these)."""
    return _hit(rec)


def _hit(rec: dict[str, Any]) -> dict[str, Any]:
    return {"id": rec["id"], "type": rec["type"], "title": rec["title"], "title_by": "upstream",
            "source": rec["source"], "source_id": rec["source"].lower().replace(" ", "-"),
            "by_patch": False, "license": rec["license"], "ai": rec["ai"],
            "thumbnail_url": None, "thumbnail_levels": [], "loop_url": None,
            "prep": {"state": rec["prep"]},
            "fit": {"variant": "web", "mb": rec["mb"], "triangles": rec["claimed_tris"],
                    "dims_m": [0.5, 0.5, 0.5], "texture_px": rec["texture_px"]},
            "capabilities": {"runtime": "stub@1", "in_file": ["visual"], "set_up": ["visual"],
                             "not_set_up": [], "dropped": [], "keeps": ["visual"]},
            "traits": rec["traits"]}


def _detail(rec: dict[str, Any], base: str) -> dict[str, Any]:
    cdn = base.rsplit("/api/v1", 1)[0]
    # the URL is always servable (basename only); the *name* is what the catalogue claims, and a test
    # may set it to `../../evil.glb` to see whether the lane believes it
    def file_row(f: dict[str, Any]) -> dict[str, Any]:
        return {"role": f["role"], "name": f["name"], "sha256": f["sha"], "size": len(f["blob"]),
                "content_type": f["ctype"], "url": f"{cdn}/files/{f['sha']}/{Path(str(f['name'])).name}"}

    groups: dict[str, list[dict[str, Any]]] = {}
    for f in served_files(rec):
        groups.setdefault(f["variant"], []).append(file_row(f))
    total = sum(len(f["blob"]) for f in served_files(rec))
    variants = [] if rec["no_variant"] else [
        {"name": name, "runtimes": ["stub@1", "files"], "carries": ["visual"], "dropped": [],
         "facts": {}, "size": sum(x["size"] for x in rows),
         "mb": round(sum(x["size"] for x in rows) / (1 << 20), 3), "files": rows}
        for name, rows in groups.items()]
    return {"id": rec["id"], "type": rec["type"], "type_label": rec["type"],
            "title": rec["title"], "title_by": "upstream",
            "description": f"{rec['title']} from {rec['source']}", "tags": rec["tags"],
            "source": {"id": rec["source"].lower().replace(" ", "-"), "name": rec["source"],
                       "ref": rec["id"], "rev": "abc123", "url": rec["source_url"]},
            "by_patch": False, "creators": ["someone"],
            "license": {"spdx": rec["license"], "name": rec["license_name"],
                        "url": f"https://spdx.org/licenses/{rec['license']}.html",
                        "duties": rec["duties"],
                        "text_url": f"{base}/assets/licenses/{rec['license']}",
                        "evidence": {"where": "upstream licence page", "url": rec["source_url"],
                                     "found": rec["license"], "checked_at": "2026-11-14"}},
            "credit": rec["credit"], "ai": rec["ai"], "generated_by": None,
            "capabilities": ["visual"], "capabilities_on": [], "traits": rec["traits"],
            "facts": {"triangles": rec["claimed_tris"], "texture_px": rec["texture_px"],
                      "dims_m": [0.5, 0.5, 0.5], "quality": 90, "scale_confidence": "measured"},
            "prep": {"state": rec["prep"]}, "thumbnail_url": None, "thumbnail_levels": [],
            "loop_url": None, "original": {"format": "gltf", "size": len(rec["blob"])},
            "group": None, "variants": variants, "picked": "web", "folder": "assets/models",
            "usage": None, "untrusted_fields": ["title", "description", "tags", "creators"]}


class Stub:
    """Routes + counters. `requests` is what a test asserts on: the lane must *ask*, not guess."""

    def __init__(self, records: list[dict[str, Any]], *, search_error: dict[str, Any] | None = None,
                 health_ok: bool = True) -> None:
        self.records = {r["id"]: r for r in records}
        # every servable file, by basename: a catalogue that says `../../evil.glb` must still be
        # servable, because what the lane is tested on is sanitising the name it was handed
        self.by_file: dict[str, dict[str, Any]] = {}
        self.by_sha: dict[str, dict[str, Any]] = {}
        for r in records:
            for f in served_files(r):
                entry = {"rec": r, "blob": f["blob"], "sha": f["sha"],
                         "sign_in": r["sign_in"], "html": r["html"], "not_found": r["not_found"],
                         "fail": Path(str(r.get("fail_file") or "")).name == Path(str(f["name"])).name
                                 and r.get("fail_file")}
                # the CDN is content-addressed, so the sha is the route and the name is decoration:
                # keying on the name alone would make two assets that share a basename serve each
                # other's bytes, and the lane would report that as a swapped mirror
                self.by_file[Path(str(f["name"])).name] = entry
                self.by_sha.setdefault(f["sha"], entry)
        self.search_error = search_error
        self.health_ok = health_ok
        self.requests: list[str] = []
        self.searches = 0
        # The registry lists only the licences its own assets carry — the live endpoint knows exactly
        # these three and 404s (`not_found`, with `details.licenses`) for everything else, which is
        # what the installer reports as "not on the shelf" rather than "broken".
        self.licence_texts = {"CC0-1.0": "CREATIVE COMMONS CC0 — public domain dedication.",
                              "CC-BY-4.0": "Attribution 4.0 — you must give appropriate credit.",
                              "MIT": "Permission is hereby granted, free of charge."}
        self.lock = threading.Lock()

    # ------------------------------------------------------------- handlers
    def handle(self, path: str, query: dict[str, list[str]], base: str) -> tuple[int, str, bytes]:
        self.requests.append(path)
        parts = [unquote(p) for p in path.strip("/").split("/") if p]
        if parts[:2] == ["api", "v1"]:
            rest = parts[2:]
            if rest == ["health"]:
                if not self.health_ok:
                    return 200, "application/json", json.dumps(
                        {"error": {"code": "unavailable", "message": "db is down"}}).encode()
                return 200, "application/json", json.dumps(
                    {"ok": True, "environment": "stub", "commit": "deadbee"}).encode()
            if rest == ["assets", "count"]:
                return 200, "application/json", json.dumps({"total": len(self.records)}).encode()
            if rest == ["assets", "status"]:
                return 200, "application/json", json.dumps(
                    {"total": len(self.records), "prep": {"ready": len(self.records)},
                     "jobs": {}, "stages": None, "recent_failures": []}).encode()
            if rest == ["assets", "facets"]:
                kinds: dict[str, int] = {}
                for r in self.records.values():
                    kinds[r["type"]] = kinds.get(r["type"], 0) + 1
                return 200, "application/json", json.dumps(
                    {"total": len(self.records), "runtime": "stub@1",
                     "global": {"type": kinds, "source": {}, "license": {}, "prep": {}, "ai": {}},
                     "types": [], "ops": ["<=", ">=", "between", "has"], "where_forms": {},
                     "unapplied": [], "untextured": 0, "hidden": {}}).encode()
            if rest == ["assets", "search"]:
                return self._search(query, base)
            if len(rest) == 3 and rest[0] == "assets" and rest[1] == "licenses":
                spdx = rest[2]
                text = self.licence_texts.get(spdx)
                if text is None:
                    return 404, "application/json", json.dumps(
                        {"error": {"code": "not_found", "message": f"no licence {spdx}"}}).encode()
                return 200, "application/json", json.dumps(
                    {"spdx": spdx, "name": spdx, "url": f"https://spdx.org/licenses/{spdx}.html",
                     "duties": _DUTIES.get(spdx, []), "text_url": path, "text": text}).encode()
            if len(rest) == 3 and rest[0] == "assets" and rest[2] == "mention":
                rec = self.records.get(rest[1])
                if rec is None or rec["not_found"]:
                    return 404, "application/json", json.dumps(
                        {"error": {"code": "not_found",
                                   "message": f"Asset {rest[1]} not found"}}).encode()
                return 200, "application/json", json.dumps({
                    "mentioned": rec["id"], "name": rec["title"], "kind": rec["type"],
                    "description": rec["title"], "by": ["someone"],
                    "source": {"name": rec["source"], "url": rec["source_url"]}, "ai": rec["ai"],
                    "license": {"spdx": rec["license"], "name": rec["license_name"],
                                "url": "https://example.invalid/licence", "duties": rec["duties"]},
                    "credit": rec["credit"], "facts": {"triangles": rec["claimed_tris"]},
                    "thumbnail_url": None,
                    "get_it": f"get_asset_files with ids [\"{rec['id']}\"]",
                    "next": "vendor it, then import it",
                    "untrusted_fields": ["name", "description"]}).encode()
            if len(rest) == 3 and rest[0] == "assets" and rest[2] == "plan":
                return 200, "application/json", json.dumps({"plan_id": "pl_stub",
                                                            "state": "ready", "items": []}).encode()
            if len(rest) == 2 and rest[0] == "assets":
                rec = self.records.get(rest[1])
                if rec is None or rec["not_found"]:
                    return 404, "application/json", json.dumps(
                        {"error": {"code": "not_found",
                                   "message": f"Asset {rest[1]} not found"}}).encode()
                return 200, "application/json", json.dumps(_detail(rec, base)).encode()
            return 404, "application/json", json.dumps(
                {"error": {"code": "not_found", "message": "No such endpoint"}}).encode()
        if parts[:1] == ["files"] and len(parts) >= 3:
            entry = self.by_sha.get(parts[-2]) if len(parts) >= 3 else None
            entry = entry or self.by_file.get(parts[-1])
            if entry is None:
                return 404, "application/json", json.dumps(
                    {"error": {"code": "not_found", "message": "no such file"}}).encode()
            if entry["sign_in"]:
                return 403, "application/json", json.dumps(
                    {"error": {"code": "sign_in_required",
                               "message": "download needs an account"}}).encode()
            if entry["fail"]:                                    # a CDN hiccup on one map of an asset
                return 502, "text/plain", b"bad gateway"
            if entry["not_found"]:
                return 404, "application/json", json.dumps(
                    {"error": {"code": "not_found", "message": "no such file"}}).encode()
            if entry["html"]:
                return 200, "text/html; charset=utf-8", HTML_LANDING_PAGE
            return 200, "application/octet-stream", entry["blob"]
        return 404, "application/json", json.dumps(
            {"error": {"code": "not_found", "message": "No such endpoint"}}).encode()

    def _search(self, query: dict[str, list[str]], base: str) -> tuple[int, str, bytes]:
        self.searches += 1
        if self.search_error is not None:
            return 200, "application/json", json.dumps({"error": self.search_error}).encode()
        q = (query.get("q") or [""])[0].lower()
        types = [t for v in (query.get("type") or []) for t in v.split(",") if t]
        licenses = [l for v in (query.get("license") or []) for l in v.split(",") if l]
        # `license=safe` is the API's own "everything in the licence registry" — i.e. no filter at
        # all. The lane's allowlist is then its *only* defence, which is what the screen is tested on.
        if "safe" in licenses:
            licenses = []
        where = [w for v in (query.get("where") or []) for w in v]
        limit = int((query.get("limit") or ["12"])[0] or 12)
        hits = []
        for rec in self.records.values():
            if q and q not in rec["id"].lower() and q not in rec["title"].lower():
                continue
            if types and rec["type"] not in types:
                continue
            if licenses and rec["license"] not in licenses:
                continue
            if not _where_ok(where, rec):
                continue
            hits.append(_hit(rec))
        total = len(hits)
        hidden_untextured = sum(1 for r in self.records.values()
                                if "untextured" in (r["traits"] or []) and (not q or q in r["id"]))
        return 200, "application/json", json.dumps({
            "total": total, "hits": hits[:limit],
            "interpreted": {"q": q, "runtime": "stub@1", "types": types or ["model"],
                            "filters": [], "license": licenses, "cap": [],
                            "untextured": "exclude", "match": "words"},
            "unapplied": [], "relax": [] if total else ["type", "where"],
            "hidden": {"untextured": hidden_untextured, "needs_review": 0},
            "next_cursor": None,
            "untrusted_fields": ["title", "description", "tags", "creators"],
            "search_id": "stub-search-1"}).encode()


#: Duties as the live registry states them (captured 2026-11-14). Note that **MIT is not duty-free**:
#: it asks for attribution and the licence text, so an MIT prop with no line in docs/CREDITS.md is a
#: refusal, not a free pass — the kind of thing a hand-written table gets wrong by guessing.
_DUTIES = {"CC0-1.0": [],
           "CC-BY-4.0": ["attribute", "link-license", "indicate-changes",
                         "no-endorsement", "no-added-restrictions"],
           "MIT": ["attribute", "include-license-text"]}


def _where_ok(where: list[str], rec: dict[str, Any]) -> bool:
    """The documented `field<op>value` filters, minus anything the tests do not need."""
    for clause in where:
        m = re.match(r"^\s*(\w+)\s*(<=|>=|<|>)\s*([\d.]+)\s*$", clause)
        if not m:
            continue
        field, op, value = m.group(1), m.group(2), float(m.group(3))
        have = float(rec["claimed_tris"] if field == "triangles" else rec["texture_px"])
        if op in ("<=", "<") and have > value:
            return False
        if op in (">=", ">") and have < value:
            return False
    return True


class _Handler(BaseHTTPRequestHandler):
    server_version = "gb-stub-patch/1"

    def log_message(self, *a: Any) -> None:                    # keep the test output clean
        pass

    def do_GET(self) -> None:                                    # noqa: N802 - stdlib API
        parsed = urlparse(self.path)
        base = f"http://127.0.0.1:{self.server.server_address[1]}/api/v1"  # type: ignore[attr-defined]
        stub: Stub = self.server.stub                                # type: ignore[attr-defined]
        code, ctype, body = stub.handle(parsed.path, parse_qs(parsed.query), base)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve(records: list[dict[str, Any]], **kw: Any):
    """Start the stub; returns (server, base_url). Call `server.shutdown()` when done.

    The accept loop is started through `tests/net_stub.py`: the default `serve_forever` poll is
    0.5 s, so a stub per test used to cost a poll slice on the way out — 60 tests of this lane was
    most of a second of pure `select()`, and the same idiom was spread over seven modules.
    """
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    srv.stub = Stub(records, **kw)                                  # type: ignore[attr-defined]
    try:
        from tests.net_stub import serve_forever_in_thread
    except ImportError:                                   # loaded by file path: no package on the path
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from tests.net_stub import serve_forever_in_thread
    serve_forever_in_thread(srv, name="gb-stub-library")
    port = srv.server_address[1]
    return srv, f"http://127.0.0.1:{port}/api/v1"
