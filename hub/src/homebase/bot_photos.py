"""Each bot's photo: GET /bots/photo/<name>, and the Bots page's Change photo.

A bot starts with a picture of its own from portraits.py. The first look gives it an animal no other bot has, and
bot_photos keeps it, so it stays the same when bots come and go. The setup owner can put an upload in its place (the Bots
page's owner and CSRF check; no MCP tool comes here). An upload is judged by its bytes, not by what the browser calls it,
then cut square and written anew by Pillow, which drops metadata and anything hidden after the image data.
"""

from __future__ import annotations

import asyncio
import hashlib
import io

from aiohttp import web
from PIL import Image, ImageOps

from homebase import portraits
from homebase.auth import iso, now
from homebase.db import Database

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 40_000_000
FORMATS = ("PNG", "JPEG", "MPO", "WEBP")  # MPO: iPhone JPEGs
SIDE = 384  # shown at 72 px at most, so sharp on a dense screen
NOT_AN_IMAGE = "Choose a PNG, JPEG or WebP picture."


class PhotoError(ValueError):
    """Not a picture we take. The message is safe to show."""


def _hash(name: str) -> int:
    """FNV-1a of the shown name, as bot_talk.js does for the bot's colour."""
    value = 2166136261
    for char in name.strip().lower():
        value = ((value ^ ord(char)) * 16777619) & 0xFFFFFFFF
    return value


def slot(name: str) -> int:
    return _hash(name) % len(portraits.BACKDROPS)


def _shown(conn) -> dict[str, str]:
    """Every agent the hub knows: profile -> the handle it shows."""
    names = {row[0]: row[0] for row in conn.execute("SELECT name FROM mcp_agents")}
    names.update((row[0], row[1]) for row in conn.execute("SELECT profile, handle FROM bot_profiles"))
    return names


def _profile(conn, name: str) -> tuple[str | None, str]:
    """(profile, shown handle) for a profile or a handle; (None, name) for one the hub doesn't know."""
    shown = _shown(conn)
    name = name.strip()
    if name in shown:
        return name, shown[name]
    return next(((profile, handle) for profile, handle in shown.items() if handle.lower() == name.lower()), (None, name))


def _portrait(conn, profile: str | None, handle: str) -> str:
    crew = list(portraits.CREW)
    first = _hash(handle) // len(portraits.BACKDROPS) % len(crew)
    if profile is None:
        return crew[first]
    row = conn.execute("SELECT portrait FROM bot_photos WHERE profile=?", (profile,)).fetchone()
    if row and row[0] in portraits.CREW:
        return row[0]
    taken = {r[0] for r in conn.execute("SELECT portrait FROM bot_photos WHERE profile IN (SELECT name FROM mcp_agents)")}
    order = crew[first:] + crew[:first]
    animal = next((name for name in order if name not in taken), order[0])
    conn.execute("INSERT INTO bot_photos(profile, portrait) VALUES(?,?) ON CONFLICT(profile) DO UPDATE SET portrait=excluded.portrait",
                 (profile, animal))
    return animal


def portrait_for(db: Database, name: str) -> str:
    with db.transaction() as conn:
        return _portrait(conn, *_profile(conn, name))


def get(db: Database, name: str) -> tuple[str, bytes]:
    """(content type, bytes) of a bot's photo: the owner's upload, or the bot's own picture."""
    with db.transaction() as conn:
        profile, handle = _profile(conn, name)
        row = conn.execute("SELECT data FROM bot_photos WHERE profile=?", (profile,)).fetchone()
        if row and row["data"]:
            return "image/webp", bytes(row["data"])
        return "image/svg+xml", portraits.svg(_portrait(conn, profile, handle), slot(handle)).encode()


def clean(data: bytes) -> bytes:
    """A square WebP of the uploaded picture, or PhotoError."""
    if not data:
        raise PhotoError("The upload was empty.")
    try:
        with Image.open(io.BytesIO(data), formats=FORMATS) as im:
            if im.width * im.height > MAX_PIXELS:
                raise PhotoError("That picture has too many pixels (40 megapixels at most).")
            im.load()
            im = ImageOps.exif_transpose(im).convert("RGBA")
            im = ImageOps.fit(im, (SIDE, SIDE), Image.Resampling.LANCZOS, centering=(0.5, 0.4))  # faces sit above the middle
            flat = Image.new("RGB", im.size, "white")
            flat.paste(im, mask=im.getchannel("A"))
        out = io.BytesIO()
        flat.save(out, "WEBP", quality=88)
    except PhotoError:
        raise
    except Exception:  # Pillow raises many types for broken or hostile files
        raise PhotoError(NOT_AN_IMAGE) from None
    return out.getvalue()


def save(db: Database, name: str, data: bytes | None) -> bool:
    """Store a cleaned upload, or None to go back to the bot's own picture. False for a bot the hub doesn't know."""
    with db.transaction() as conn:
        profile, handle = _profile(conn, name)
        if profile is None:
            return False
        _portrait(conn, profile, handle)
        conn.execute("UPDATE bot_photos SET data=?, changed_at=? WHERE profile=?", (data, iso(now()), profile))
    return True


async def photo(request: web.Request) -> web.Response:
    from homebase.server import own_board

    content_type, data = await asyncio.to_thread(get, own_board(request).db, request.match_info["name"])
    tag = '"' + hashlib.sha256(data).hexdigest()[:20] + '"'
    headers = {"ETag": tag, "Cache-Control": "private, no-cache", "Content-Security-Policy": "default-src 'none'; sandbox"}
    if request.headers.get("If-None-Match") == tag:
        return web.Response(status=304, headers=headers)
    return web.Response(body=data, content_type=content_type, headers=headers)


async def uploaded(request: web.Request) -> web.Response:
    """The bots that wear an upload, so the Bots page offers their own picture back only there."""
    from homebase.server import DB, require_setup_owner

    require_setup_owner(request)

    def names() -> list[str]:
        with request.app[DB].connect() as conn:
            shown = _shown(conn)
            return sorted(shown.get(row[0], row[0]) for row in conn.execute("SELECT profile FROM bot_photos WHERE data IS NOT NULL"))
    return web.json_response({"uploaded": await asyncio.to_thread(names)})


async def change(request: web.Request) -> web.Response:
    from homebase.bots_web import _check_click
    from homebase.server import DB, _read_capped

    _check_click(request)
    try:
        data = None
        if request.method == "POST":
            data = await asyncio.to_thread(clean, await _read_capped(request, MAX_UPLOAD_BYTES))
    except web.HTTPRequestEntityTooLarge:
        return web.json_response({"error": f"A photo can be up to {max(1, MAX_UPLOAD_BYTES // (1024 * 1024))} MB."}, status=413)
    except PhotoError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    if not await asyncio.to_thread(save, request.app[DB], request.match_info["name"], data):
        return web.json_response({"error": "The hub doesn't know that bot."}, status=404)
    return web.json_response({"ok": True})


def routes(app: web.Application) -> None:
    app.router.add_get("/bots/photo/{name}", photo)
    app.router.add_get("/api/bots/photos", uploaded)
    app.router.add_post("/api/bots/photo/{name}", change)
    app.router.add_delete("/api/bots/photo/{name}", change)
