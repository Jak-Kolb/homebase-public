from __future__ import annotations

import asyncio
import io
from pathlib import Path

import aiohttp
import pytest
from pypdf import PdfReader

from study_hub.notes import NotesStore
from study_hub.server import NOTES
from study_hub.pdf_view import (
    build_viewing_pdf,
    ensure_viewing_pdf,
    first_page_bytes,
    read_viewing_pdf,
)
from tests.conftest import origin_for, signup
from tests.test_notes import tiny_pdf


def fat_image_pdf() -> bytes:
    """A one-page PDF with selectable text and a large uncompressed RGB image."""
    import pikepdf
    from pikepdf import Dictionary, Name, Stream

    width = height = 800
    raw = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            i = (y * width + x) * 3
            raw[i] = (x * 3) % 256
            raw[i + 1] = (y * 5) % 256
            raw[i + 2] = (x + y) % 256
    pdf = pikepdf.new()
    image = Stream(pdf, bytes(raw))
    image.Type = Name.XObject
    image.Subtype = Name.Image
    image.Width = width
    image.Height = height
    image.ColorSpace = Name.DeviceRGB
    image.BitsPerComponent = 8
    try:
        image.write(bytes(raw), compress=False)
    except TypeError:
        image.write(bytes(raw))
    if "/Filter" in image:
        del image.Filter
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = Dictionary(
        XObject=Dictionary(Im1=image),
        Font=Dictionary(F1=Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica)),
    )
    page.Contents = Stream(
        pdf,
        b"BT /F1 18 Tf 72 720 Td (Hello formants) Tj ET\nq 400 0 0 400 106 200 cm /Im1 Do Q\n",
    )
    packed = io.BytesIO()
    pdf.save(packed, linearize=False, compress_streams=False)
    return packed.getvalue()


def test_viewing_copy_shrinks_keeps_text_and_skips_tiny(tmp_path: Path):
    original = tmp_path / "chapter.pdf"
    original.write_bytes(fat_image_pdf())
    orig_size = original.stat().st_size
    assert orig_size > 400_000
    data, info = build_viewing_pdf(original)
    assert info["linearized"] is False  # linearized copies made pdf.js fetch every page; see pdf_view
    assert info["images_changed"] >= 1
    assert len(data) < orig_size * 0.5
    assert b"/ObjStm" in data
    text = PdfReader(io.BytesIO(data)).pages[0].extract_text() or ""
    assert "Hello formants" in text
    assert original.stat().st_size == orig_size

    view_dir = tmp_path / "notes_view"
    used = ensure_viewing_pdf(original, view_dir)
    assert used is not None and used.is_file()
    assert used.stat().st_size == len(data)
    assert read_viewing_pdf(original, view_dir) == used
    assert ensure_viewing_pdf(original, view_dir) == used

    tiny = tmp_path / "tiny.pdf"
    tiny.write_bytes(tiny_pdf("Cochlear implant electrode arrays"))
    tiny_view = ensure_viewing_pdf(tiny, view_dir)  # used only if it is no larger
    assert tiny_view is None or tiny_view.stat().st_size <= tiny.stat().st_size
    assert read_viewing_pdf(tiny, view_dir) == tiny_view
    hint = first_page_bytes(data)
    assert hint is None


def test_store_viewing_copy_does_not_touch_original(tmp_path: Path):
    store = NotesStore(tmp_path / "notes", tmp_path / "cache")
    info = store.save_upload("SCI 101", "chapter.pdf", fat_image_pdf())
    path = store.resolve(info.path)
    before = path.read_bytes()
    view = store.viewing_copy(info.path, True)
    assert view is not None
    assert path.read_bytes() == before
    assert view.stat().st_size < len(before)
    view_name = view
    store.trash(info.path)
    assert path.exists() is False
    assert view_name.exists() is False


async def test_raw_serves_viewing_copy_ranges_and_original_download(client):
    assert (await signup(client, "jak", "1234")).status == 201
    origin = {"Origin": origin_for(client)}
    raw = fat_image_pdf()
    form = aiohttp.FormData()
    form.add_field("subject", "SCI 101")
    form.add_field("files", raw, filename="chapter.pdf", content_type="application/pdf")
    uploaded = await client.post("/api/notes/upload", data=form, headers=origin)
    body = await uploaded.json()
    assert uploaded.status == 200, body
    path = body["saved"][0]["path"]
    # The raw endpoint never builds the copy itself (that blocked the first page); the
    # worker does. Build it here so the test doesn't race the worker.
    store = client.server.app[NOTES]
    assert await asyncio.to_thread(store.viewing_copy, path, True) is not None
    info = await (await client.get("/api/notes/file", params={"path": path})).json()
    assert info["view"] == "copy"

    viewed = await client.get("/api/notes/raw", params={"path": path, "variant": "copy"})
    assert viewed.status == 200
    viewed_bytes = await viewed.read()
    assert viewed.headers.get("Accept-Ranges", "").lower() == "bytes"
    assert viewed.headers.get("Content-Type", "").startswith("application/pdf")
    assert "inline" in viewed.headers.get("Content-Disposition", "")
    assert len(viewed_bytes) < len(raw) * 0.5
    assert b"/ObjStm" in viewed_bytes
    extracted = PdfReader(io.BytesIO(viewed_bytes)).pages[0].extract_text() or ""
    assert "Hello formants" in extracted

    ranged = await client.get(
        "/api/notes/raw",
        params={"path": path, "variant": "copy"},
        headers={"Range": "bytes=0-1023"},
    )
    assert ranged.status == 206
    chunk = await ranged.read()
    assert len(chunk) == 1024
    assert chunk == viewed_bytes[:1024]
    assert ranged.headers.get("Accept-Ranges", "").lower() == "bytes"
    assert ranged.headers.get("Content-Range", "").startswith("bytes 0-1023/")

    download = await client.get("/api/notes/raw", params={"path": path, "download": "1"})
    assert download.status == 200
    downloaded = await download.read()
    assert downloaded == raw
    assert "attachment" in download.headers.get("Content-Disposition", "")
    assert len(downloaded) > len(viewed_bytes)


async def test_raw_original_variant_serves_ranges_without_building(client):
    """variant=original pins the original bytes, answers Range with 206, and the default
    request never waits for a viewing copy to be built."""
    assert (await signup(client, "jak", "1234")).status == 201
    origin = {"Origin": origin_for(client)}
    raw = fat_image_pdf()
    form = aiohttp.FormData()
    form.add_field("subject", "SCI 101")
    form.add_field("files", raw, filename="chapter.pdf", content_type="application/pdf")
    path = (await (await client.post("/api/notes/upload", data=form, headers=origin)).json())["saved"][0]["path"]

    head = await client.get("/api/notes/raw", params={"path": path, "variant": "original"})
    assert head.status == 200
    assert head.headers.get("Accept-Ranges", "").lower() == "bytes"
    assert int(head.headers["Content-Length"]) == len(raw)
    assert "Content-Encoding" not in head.headers
    assert await head.read() == raw

    part = await client.get(
        "/api/notes/raw", params={"path": path, "variant": "original"}, headers={"Range": "bytes=1000-1999"}
    )
    assert part.status == 206
    assert part.headers["Content-Range"] == f"bytes 1000-1999/{len(raw)}"
    assert int(part.headers["Content-Length"]) == 1000
    assert await part.read() == raw[1000:2000]

    tail = await client.get(
        "/api/notes/raw", params={"path": path, "variant": "original"}, headers={"Range": "bytes=-500"}
    )
    assert tail.status == 206
    assert await tail.read() == raw[-500:]

    bad = await client.get(
        "/api/notes/raw", params={"path": path, "variant": "original"}, headers={"Range": f"bytes={len(raw) + 10}-"}
    )
    assert bad.status == 416


async def test_static_files_revalidate_instead_of_no_store(client):
    resp = await client.get("/static/app.css")
    assert resp.status == 200
    assert resp.headers["Cache-Control"] == "no-cache"
    assert resp.headers.get("ETag") or resp.headers.get("Last-Modified")
