"""Images pasted into board posts. board.js uploads them and links them in the post's markdown
as ![image](/board/images/<id>).

Only the owner's admin web session uploads (server.py). Each upload is opened and re-encoded with
Pillow, which drops metadata (a photo's location, camera details) and anything appended after
the image data; JPEGs stay JPEG, everything else is stored as PNG. Images live in the hub
database (board_images), named by a hash of the stored bytes, and are never deleted, so the
board's record stays complete after the owner deletes a post. They are shown only to the admin
session (server.py) and to agents with board:read, attached to get_post (mcp_tools/board.py).
"""

from __future__ import annotations

import base64
import hashlib
import io
import re

from PIL import Image, ImageOps

from homebase.auth import iso, now
from homebase.db import Database

MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MAX_PIXELS = 40_000_000
FORMATS = ("PNG", "JPEG", "MPO", "GIF", "WEBP")  # MPO: iPhone JPEGs
URL_PREFIX = "/board/images/"
ID_RE = re.compile(r"[0-9a-f]{32}")
REF_RE = re.compile(r"/board/images/([0-9a-f]{32})(?![0-9a-f])")
AGENT_MAX_SIDE = 1568  # larger images are scaled down by the model anyway
AGENT_MAX_IMAGES = 4


class ImageError(ValueError):
    """Not an image the board accepts. The message is safe to show."""


def add(db: Database, data: bytes, by: str) -> str:
    """Check, re-encode and store an image; returns its id (the same image twice gets one id)."""
    if not data:
        raise ImageError("The upload was empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ImageError(f"Images can be up to {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.format not in FORMATS:
                raise ImageError("Only PNG, JPEG, GIF and WebP images can go on the board.")
            if im.width * im.height > MAX_PIXELS:
                raise ImageError("That image has too many pixels (40 megapixels at most).")
            jpeg = im.format in ("JPEG", "MPO")
            im.load()
            img = ImageOps.exif_transpose(im)  # keep photos upright once their metadata is gone
            out = io.BytesIO()
            if jpeg:
                img.convert("RGB").save(out, "JPEG", quality=92)
            else:
                if img.mode not in ("1", "L", "LA", "P", "RGB", "RGBA"):
                    img = img.convert("RGBA")
                img.save(out, "PNG")
            width, height = img.size
    except ImageError:
        raise
    except Exception:  # Pillow raises many types for broken or hostile files
        raise ImageError("That file isn't an image the board can show (PNG, JPEG, GIF or WebP).") from None
    stored = out.getvalue()
    image_id = hashlib.sha256(stored).hexdigest()[:32]
    with db.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO board_images (id, content_type, data, width, height, uploaded_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (image_id, "image/jpeg" if jpeg else "image/png", stored, width, height, by, iso(now())),
        )
    return image_id


def get(db: Database, image_id: str) -> tuple[str, bytes] | None:
    """(content type, bytes) of a stored image, or None."""
    if not isinstance(image_id, str) or not ID_RE.fullmatch(image_id):
        return None
    with db.connect() as conn:
        row = conn.execute("SELECT content_type, data FROM board_images WHERE id = ?", (image_id,)).fetchone()
    return (row["content_type"], bytes(row["data"])) if row else None


def for_agents(db: Database, text: str) -> tuple[list[dict], int]:
    """MCP image blocks for the board images `text` links, in order: at most AGENT_MAX_IMAGES,
    scaled to AGENT_MAX_SIDE and sent as JPEG. Returns (blocks, number of images linked)."""
    ids = list(dict.fromkeys(REF_RE.findall(text or "")))
    blocks = []
    for image_id in ids[:AGENT_MAX_IMAGES]:
        found = get(db, image_id)
        if found is None:
            continue
        with Image.open(io.BytesIO(found[1])) as im:
            im.thumbnail((AGENT_MAX_SIDE, AGENT_MAX_SIDE))
            rgba = im.convert("RGBA")
        flat = Image.new("RGB", rgba.size, "white")
        flat.paste(rgba, mask=rgba.getchannel("A"))
        out = io.BytesIO()
        flat.save(out, "JPEG", quality=85)
        blocks.append({"type": "image", "data": base64.b64encode(out.getvalue()).decode("ascii"), "mimeType": "image/jpeg"})
    return blocks, len(ids)
