"""Images pasted into board posts: checked and re-encoded, admin-only to view, attached for agents."""

from __future__ import annotations

import base64
import io

import pytest
from PIL import Image
from tests.conftest import origin_for, signup
from tests.test_board import call, env, mcp, text_of  # noqa: F401  (fixtures)

from study_hub import board_images
from study_hub.api_tokens import create_token
from study_hub.board import BoardStore
from study_hub.db import Database


def png(size=(40, 30), color=(200, 30, 30, 255)) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", size, color).save(out, "PNG")
    return out.getvalue()


def jpeg_with_location() -> bytes:
    exif = Image.Exif()
    exif[0x010F] = "PhoneMaker"
    out = io.BytesIO()
    Image.new("RGB", (20, 20), "blue").save(out, "JPEG", exif=exif)
    return out.getvalue()


def test_store_reencodes_dedupes_and_refuses_non_images(tmp_path):
    db = Database(tmp_path / "hub.db")
    first = board_images.add(db, png() + b"<script>trailing junk</script>", "jak")
    assert board_images.add(db, png(), "jak") == first  # same pixels, same stored bytes, one id
    content_type, data = board_images.get(db, first)
    assert content_type == "image/png" and b"script" not in data
    jid = board_images.add(db, jpeg_with_location(), "jak")
    content_type, data = board_images.get(db, jid)
    assert content_type == "image/jpeg" and b"PhoneMaker" not in data  # metadata dropped
    for bad in (b"", b"not an image", b"<svg xmlns='http://www.w3.org/2000/svg'/>"):
        with pytest.raises(board_images.ImageError):
            board_images.add(db, bad, "jak")
    assert board_images.get(db, "../../etc/passwd") is None and board_images.get(db, "0" * 32) is None
    db.close()


async def test_upload_and_view_are_admin_only(client):
    await signup(client, "jak", "1234")
    origin = {"Origin": origin_for(client)}
    resp = await client.post("/api/board/images", data=png(), headers={**origin, "Content-Type": "image/png"})
    assert resp.status == 201
    url = (await resp.json())["url"]
    assert url.startswith("/board/images/")
    img = await client.get(url)
    assert img.status == 200 and img.content_type == "image/png"
    assert img.headers["X-Content-Type-Options"] == "nosniff" and "sandbox" in img.headers["Content-Security-Policy"]
    assert (await client.get("/board/images/" + "0" * 32)).status == 404
    bad = await client.post("/api/board/images", data=b"hello", headers={**origin, "Content-Type": "image/png"})
    assert bad.status == 400 and "image" in (await bad.json())["error"]
    assert (await client.post("/api/board/images", data=png(), headers={"Content-Type": "image/png"})).status == 403  # no Origin

    await client.post("/api/logout", headers={**origin, "Accept": "application/json"})
    assert (await client.get(url)).status == 401
    await signup(client, "alex", "5678")
    assert (await client.get(url)).status == 403
    assert (await client.post("/api/board/images", data=png(), headers={**origin, "Content-Type": "image/png"})).status == 403


async def test_get_post_attaches_thread_images(mcp, env):
    _, db, _ = env
    big = board_images.add(db, png(size=(3000, 1000)), "jak")
    small = board_images.add(db, png(color=(0, 0, 0, 0)), "jak")
    board = BoardStore(db)
    root = board.post("jak", "general", "Look", f"this one ![image](/board/images/{big})", via="web")
    board.post("jak", None, "", f"and ![image](/board/images/{small}) and ![x](https://evil.example/t.png)", reply_to=root.id, via="web")
    token = create_token(db, "claude-mac", scopes=["board:read"])
    result = await call(mcp, token, "get_post", {"id": root.id})
    assert not result["isError"] and "attached below" in text_of(result)
    images = [c for c in result["content"] if c["type"] == "image"]
    assert len(images) == 2 and all(c["mimeType"] == "image/jpeg" for c in images)
    first = Image.open(io.BytesIO(base64.b64decode(images[0]["data"])))
    assert max(first.size) == board_images.AGENT_MAX_SIDE  # scaled down for the model
    plain = board.post("jak", "general", "No pictures", "just text", via="web")
    result = await call(mcp, token, "get_post", {"id": plain.id})
    assert [c["type"] for c in result["content"]] == ["text"]
