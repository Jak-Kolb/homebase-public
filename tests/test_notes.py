from __future__ import annotations

from pathlib import Path

import aiohttp
import pytest

from study_hub.notes import NoteError, NotesStore, split_markdown, windows
from tests.conftest import origin_for, signup

LECTURE = """# Lecture 3: Vowels

Intro text about the course.

## Formants

F1 and F2 formant frequencies separate the vowels. Tongue height lowers F1.

## Voice onset time

VOT separates voiced and voiceless stops.
"""


def tiny_pdf(text: str) -> bytes:
    """A one-page PDF with real text, built by hand with a valid xref table."""
    stream = f"BT /F1 18 Tf 20 100 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 144] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


@pytest.fixture
def store(tmp_path: Path) -> NotesStore:
    root = tmp_path / "notes"
    (root / "SCI 101").mkdir(parents=True)
    (root / "SCI 101" / "lecture-03.md").write_text(LECTURE)
    (root / "BCI papers").mkdir()
    (root / "BCI papers" / "implant.pdf").write_bytes(tiny_pdf("Cochlear implant electrode arrays"))
    (root / "Empty subject").mkdir()
    (root / ".trash").mkdir()
    (root / ".trash" / "old.md").write_text("# hidden\nformant formant formant")
    return NotesStore(root, tmp_path / "cache")


def test_split_and_window():
    blocks = split_markdown(LECTURE)
    assert [h for h, _ in blocks] == ["Lecture 3: Vowels", "Formants", "Voice onset time"]
    pieces = windows("a" * 50 + "\n\n" + "b" * 50, size=60)
    assert pieces == ["a" * 50, "b" * 50]
    assert all(len(p) <= 60 for p in windows("x" * 200, size=60))


def test_listing_skips_hidden_and_reads_titles(store: NotesStore):
    assert store.subjects() == ["BCI papers", "Empty subject", "SCI 101"]
    notes = {n.path: n for n in store.notes()}
    assert set(notes) == {"BCI papers/implant.pdf", "SCI 101/lecture-03.md"}
    assert notes["SCI 101/lecture-03.md"].title == "Lecture 3: Vowels"
    assert notes["BCI papers/implant.pdf"].kind == "pdf"
    assert [n.path for n in store.notes("sci 101")] == ["SCI 101/lecture-03.md"]


@pytest.mark.parametrize(
    "bad",
    ["../x.md", "lecture.md", "SCI 101/../../x.md", ".trash/old.md", "SCI 101/run.foo", "/etc/passwd", ""],
)
def test_resolve_rejects_bad_paths(store: NotesStore, bad: str):
    with pytest.raises(NoteError):
        store.resolve(bad)


def test_pdf_text_is_extracted_and_cached(store: NotesStore, tmp_path: Path):
    text = store.text("BCI papers/implant.pdf")
    assert "## page 1" in text and "Cochlear implant electrode arrays" in text
    assert list((tmp_path / "cache").glob("*.md"))


def test_search_ranks_sections_and_filters_subject(store: NotesStore):
    hits = store.search("formant frequencies")
    assert hits and hits[0].section.path == "SCI 101/lecture-03.md"
    assert hits[0].section.where == "Formants"
    assert all(h.section.path != ".trash/old.md" for h in hits)
    assert store.search("cochlear electrode")[0].section.where == "page 1"
    assert store.search("formant", subject="BCI papers") == []
    assert store.search("the and of") == []


def test_search_sees_new_files(store: NotesStore):
    assert store.search("myelination") == []
    store.save_text("SCI 101/new.md", "# New\nmyelination of the auditory nerve")
    assert store.search("myelination")[0].section.path == "SCI 101/new.md"


def test_save_rules(store: NotesStore):
    with pytest.raises(NoteError):
        store.save_text("SCI 101/sub/deep.md", "x")
    with pytest.raises(NoteError):
        store.save_text("BCI papers/implant.pdf", "x")
    with pytest.raises(NoteError):
        store.save_text("Bad/Subject!/x.md", "x")
    info = store.save_text("CHEM 201/week 1.md", "# Week 1\nhello")
    assert info.subject == "CHEM 201" and info.title == "Week 1"


def test_upload_replaces_into_trash_and_trash_moves(store: NotesStore):
    store.save_upload("SCI 101", "lecture-03.md", b"# Replaced\n")
    assert store.text("SCI 101/lecture-03.md") == "# Replaced\n"
    trashed = list((store.root / ".trash").rglob("lecture-03.md"))
    assert len(trashed) == 1 and "Formants" in trashed[0].read_text()
    store.trash("SCI 101/lecture-03.md")
    assert not (store.root / "SCI 101" / "lecture-03.md").exists()
    assert len(list((store.root / ".trash").rglob("lecture-03.md"))) == 2
    with pytest.raises(NoteError):
        store.save_upload("SCI 101", "virus.exe", b"x")
    assert store.save_upload("SCI 101", "C:\\Users\\me\\My Notes!.md", b"x").path == "SCI 101/My Notes-.md"


# ----------------------------------------------------------------- HTTP


async def test_notes_api_admin_flow(client):
    assert (await signup(client, "jak", "1234")).status == 201
    origin = {"Origin": origin_for(client)}

    home = await (await client.get("/")).text()
    assert "href='/notes'>Materials</a>" in home
    assert home.index("href='/notes'>Materials</a>") < home.index("<span>jak</span>")
    assert "Notes library" not in home
    page = await client.get("/notes")
    html = await page.text()
    assert page.status == 200 and "notes.js" in html
    assert "<h1>Materials</h1>" in html
    assert "href='/notes'>Materials</a>" in html
    assert '<select id="uploadSubject"' in html
    assert "+ New subject" in html
    assert 'id="dropZone"' in html

    form = aiohttp.FormData()
    form.add_field("subject", "SCI 101")
    form.add_field("files", LECTURE.encode(), filename="lecture-03.md", content_type="text/markdown")
    form.add_field("files", b"x", filename="bad.exe")
    resp = await client.post("/api/notes/upload", data=form, headers=origin)
    body = await resp.json()
    assert resp.status == 200, body
    assert [n["path"] for n in body["saved"]] == ["SCI 101/lecture-03.md"]
    assert len(body["errors"]) == 1

    listing = await (await client.get("/api/notes")).json()
    assert listing["subjects"][0]["name"] == "SCI 101"

    hits = (await (await client.get("/api/notes/search", params={"q": "voiceless stops"})).json())["hits"]
    assert hits[0]["where"] == "Voice onset time"

    resp = await client.put(
        "/api/notes/file", params={"path": "SCI 101/quiz.md"}, json={"text": "# Quiz\nQ1"}, headers=origin
    )
    assert resp.status == 200
    note = await (await client.get("/api/notes/file", params={"path": "SCI 101/quiz.md"})).json()
    assert note["title"] == "Quiz" and note["text"] == "# Quiz\nQ1"

    raw = await client.get("/api/notes/raw", params={"path": "SCI 101/quiz.md"})
    assert raw.headers["Content-Type"].startswith("text/plain")
    assert await raw.text() == "# Quiz\nQ1"
    download = await client.get("/api/notes/raw", params={"path": "SCI 101/quiz.md", "download": "1"})
    assert "attachment" in download.headers.get("Content-Disposition", "")
    assert "nosniff" in download.headers.get("X-Content-Type-Options", "")

    resp = await client.delete("/api/notes/file", params={"path": "SCI 101/quiz.md"}, headers=origin)
    assert resp.status == 200
    gone = await client.get("/api/notes/file", params={"path": "SCI 101/quiz.md"})
    assert gone.status == 400


async def test_notes_writes_need_origin(client):
    await signup(client, "jak", "1234")
    resp = await client.put("/api/notes/file", params={"path": "S/x.md"}, json={"text": "x"})
    assert resp.status == 403


async def test_notes_are_admin_only(client):
    await signup(client, "jak", "1234")
    await client.post("/api/logout", headers={"Origin": origin_for(client), "Accept": "application/json"})
    await signup(client, "alex", "5678")
    assert (await client.get("/api/notes")).status == 403
    assert (await client.get("/api/notes/search", params={"q": "x"})).status == 403
    assert (await client.get("/api/notes/file", params={"path": "S/x.md"})).status == 403
    assert (await client.get("/api/notes/raw", params={"path": "S/x.md"})).status == 403
    assert (await client.get("/api/notes/raw", params={"path": "S/x.md", "download": "1"})).status == 403
    assert (
        await client.post(
            "/api/notes/subjects",
            json={"name": "Nope"},
            headers={"Origin": origin_for(client)},
        )
    ).status == 403
    assert (await client.get("/notes")).status == 403
    home = await (await client.get("/")).text()
    assert "Notes library" not in home
    assert "Materials" not in home
    assert "href='/notes'" not in home


async def test_raw_rejects_traversal_and_needs_login(client):
    await signup(client, "jak", "1234")
    assert (await client.get("/api/notes/raw", params={"path": "../../etc/passwd"})).status == 404
    assert (await client.get("/api/notes/raw", params={"path": "SCI 101/../../etc/passwd"})).status == 404
    await client.post("/api/logout", headers={"Origin": origin_for(client), "Accept": "application/json"})
    assert (await client.get("/api/notes/raw", params={"path": "S/x.md"})).status == 401


async def test_notes_need_login(client):
    assert (await client.get("/api/notes")).status == 401
    resp = await client.post(
        "/api/notes/subjects", json={"name": "X"}, headers={"Origin": origin_for(client)}
    )
    assert resp.status == 401
    resp = await client.get("/notes", allow_redirects=False)
    assert resp.status == 302 and resp.headers["Location"].startswith("/login")


def test_create_subject(store: NotesStore):
    assert store.create_subject("CHEM 201") == "CHEM 201"
    assert "CHEM 201" in store.subjects()
    assert (store.root / "CHEM 201").is_dir()
    with pytest.raises(NoteError, match="already exists"):
        store.create_subject("chem 201")
    with pytest.raises(NoteError):
        store.create_subject("bad/name")
    with pytest.raises(NoteError):
        store.create_subject("")


async def test_create_subject_api(client):
    await signup(client, "jak", "1234")
    origin = {"Origin": origin_for(client)}
    resp = await client.post("/api/notes/subjects", json={"name": "SCI 101"}, headers=origin)
    assert resp.status == 201
    assert (await resp.json())["name"] == "SCI 101"
    listing = await (await client.get("/api/notes")).json()
    assert listing["subjects"][0]["name"] == "SCI 101"
    assert listing["subjects"][0]["notes"] == []
    again = await client.post("/api/notes/subjects", json={"name": "sci 101"}, headers=origin)
    assert again.status == 400
    bad = await client.post("/api/notes/subjects", json={"name": "no/slash"}, headers=origin)
    assert bad.status == 400
    assert (await client.post("/api/notes/subjects", json={"name": "X"})).status == 403
