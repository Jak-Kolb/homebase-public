from __future__ import annotations

import aiohttp
import pytest

from study_hub.annotations import AnnotationError, AnnotationStore
from study_hub.db import Database
from tests.conftest import login, origin_for, signup
from tests.test_notes import tiny_pdf


UID = 1


@pytest.fixture
def store(tmp_path) -> AnnotationStore:
    db = Database(tmp_path / "hub.db")
    with db.transaction() as conn:  # annotations belong to a user
        conn.execute(
            "INSERT INTO users (id, username, pin_salt, pin_hash, is_admin, created_at) VALUES (?, 'jak', x'00', x'00', 1, 'now')",
            (UID,),
        )
    return AnnotationStore(db)


def test_create_validates_and_normalizes(store: AnnotationStore):
    a = store.create("S/ch1.pdf", 2, "highlight", [[0.1, 0.2, 0.3, 0.02], [0.1, 0.23, 0.25, 0.02]], "green", "  some \n text ", user_id=UID)
    assert a.page == 2 and a.color == "green" and a.quote == "some text" and len(a.rects) == 2
    n = store.create("S/ch1.pdf", 1, "note", [[0.5, 0.5, 0.4, 0.4]], note=" remember this ", user_id=UID)
    assert n.rects == [[0.5, 0.5, 0.0, 0.0]] and n.note == "remember this"
    assert [x.id for x in store.list("S/ch1.pdf", user_id=UID)] == [n.id, a.id]  # ordered by page
    assert store.list("S/other.pdf", user_id=UID) == []


@pytest.mark.parametrize(
    "args",
    [
        (0, "highlight", [[0.1, 0.1, 0.1, 0.1]], "yellow", None),
        (1, "scribble", [[0.1, 0.1, 0.1, 0.1]], "yellow", None),
        (1, "highlight", [], "yellow", None),
        (1, "highlight", [[0.1, 0.1, 0.1]], "yellow", None),
        (1, "highlight", [[0.1, 0.1, 2.0, 0.1]], "yellow", None),
        (1, "highlight", [[0.1, 0.1, 0.0, 0.1]], "yellow", None),
        (1, "highlight", [[0.1, "x", 0.1, 0.1]], "yellow", None),
        (1, "highlight", [[0.1, 0.1, 0.1, 0.1]], "red", None),
        (1, "note", [[0.1, 0.1, 0, 0]], "yellow", ""),
        ("1", "highlight", [[0.1, 0.1, 0.1, 0.1]], "yellow", None),
    ],
)
def test_create_rejects_bad_input(store: AnnotationStore, args):
    page, kind, rects, color, note = args
    with pytest.raises(AnnotationError):
        store.create("S/ch1.pdf", page, kind, rects, color, None, note, user_id=UID)


def test_update_and_delete(store: AnnotationStore):
    a = store.create("S/ch1.pdf", 1, "highlight", [[0.1, 0.1, 0.2, 0.02]], user_id=UID)
    b = store.update(a.id, user_id=UID, color="pink", note="why?")
    assert (b.color, b.note) == ("pink", "why?")
    assert store.update(a.id, user_id=UID, note="").note == ""
    n = store.create("S/ch1.pdf", 1, "note", [[0.2, 0.2, 0, 0]], note="x", user_id=UID)
    with pytest.raises(AnnotationError):
        store.update(n.id, user_id=UID, note="  ")
    assert store.delete(a.id, user_id=UID) is True
    assert store.delete(a.id, user_id=UID) is False
    with pytest.raises(AnnotationError):
        store.update(a.id, user_id=UID, note="gone")


async def _upload_pdf(client) -> str:
    form = aiohttp.FormData()
    form.add_field("subject", "SCI 101")
    form.add_field("files", tiny_pdf("Formant transitions"), filename="chapter.pdf", content_type="application/pdf")
    resp = await client.post("/api/notes/upload", data=form, headers={"Origin": origin_for(client)})
    assert resp.status == 200
    return (await resp.json())["saved"][0]["path"]


async def test_annotation_api_crud(client):
    assert (await signup(client, "jak", "1234")).status == 201
    origin = {"Origin": origin_for(client)}
    path = await _upload_pdf(client)

    empty = await (await client.get("/api/notes/annotations", params={"path": path})).json()
    assert empty == {"path": path, "annotations": []}

    resp = await client.post(
        "/api/notes/annotations",
        json={"path": path, "page": 1, "kind": "highlight", "color": "blue", "rects": [[0.1, 0.1, 0.5, 0.03]], "quote": "Formant"},
        headers=origin,
    )
    assert resp.status == 201
    hl = (await resp.json())["annotation"]
    assert hl["color"] == "blue" and hl["path"] == path

    resp = await client.post(
        "/api/notes/annotations",
        json={"path": path, "page": 1, "kind": "note", "rects": [[0.8, 0.9, 0, 0]], "note": "Ask in office hours"},
        headers=origin,
    )
    assert resp.status == 201
    note = (await resp.json())["annotation"]

    resp = await client.patch(f"/api/notes/annotations/{hl['id']}", json={"note": "F2 slope", "color": "yellow"}, headers=origin)
    assert resp.status == 200
    assert (await resp.json())["annotation"]["note"] == "F2 slope"

    listing = (await (await client.get("/api/notes/annotations", params={"path": path})).json())["annotations"]
    assert {(a["kind"], a["color"], a["note"]) for a in listing} == {
        ("highlight", "yellow", "F2 slope"),
        ("note", "yellow", "Ask in office hours"),
    }

    assert (await client.delete(f"/api/notes/annotations/{note['id']}", headers=origin)).status == 200
    assert (await client.delete(f"/api/notes/annotations/{note['id']}", headers=origin)).status == 404
    listing = (await (await client.get("/api/notes/annotations", params={"path": path})).json())["annotations"]
    assert [a["id"] for a in listing] == [hl["id"]]

    bad = await client.post(
        "/api/notes/annotations",
        json={"path": path, "page": 1, "kind": "highlight", "rects": [[0.1, 0.1, 5, 0.1]]},
        headers=origin,
    )
    assert bad.status == 400
    missing = await client.post(
        "/api/notes/annotations",
        json={"path": "SCI 101/nope.pdf", "page": 1, "kind": "note", "rects": [[0.1, 0.1, 0, 0]], "note": "x"},
        headers=origin,
    )
    assert missing.status == 400
    assert (await client.get("/api/notes/annotations", params={"path": "../../etc/passwd"})).status == 400


async def test_annotation_writes_need_origin_admin_and_login(client):
    assert (await signup(client, "jak", "1234")).status == 201
    path = await _upload_pdf(client)
    origin = {"Origin": origin_for(client)}
    body = {"path": path, "page": 1, "kind": "note", "rects": [[0.1, 0.1, 0, 0]], "note": "x"}
    assert (await client.post("/api/notes/annotations", json=body)).status == 403  # no Origin
    assert (await client.post("/api/notes/annotations", json=body, headers={"Origin": "https://evil.example"})).status == 403
    created = await client.post("/api/notes/annotations", json=body, headers=origin)
    ann_id = (await created.json())["annotation"]["id"]
    assert (await client.patch(f"/api/notes/annotations/{ann_id}", json={"note": "y"})).status == 403
    assert (await client.delete(f"/api/notes/annotations/{ann_id}")).status == 403

    # A second, non-admin account can't read or write annotations.
    await client.post("/api/logout", headers={"Origin": origin_for(client), "Accept": "application/json"})
    assert (await signup(client, "guest", "5678")).status == 201
    assert (await client.get("/api/notes/annotations", params={"path": path})).status == 403
    assert (await client.post("/api/notes/annotations", json=body, headers=origin)).status == 403
    assert (await client.delete(f"/api/notes/annotations/{ann_id}", headers=origin)).status == 403

    await client.post("/api/logout", headers={"Origin": origin_for(client), "Accept": "application/json"})
    assert (await client.get("/api/notes/annotations", params={"path": path})).status == 401
    assert (await login(client, "jak", "1234")).status == 200
    assert (await client.get("/api/notes/annotations", params={"path": path})).status == 200


def test_highlight_comment_is_created_in_one_step(store: AnnotationStore):
    # The margin composer posts the highlight and its comment together, so Cancel leaves nothing behind.
    a = store.create("S/ch1.pdf", 3, "highlight", [[0.1, 0.4, 0.5, 0.02]], "yellow", "quoted words", note=" first line\nsecond line ", user_id=UID)
    assert a.kind == "highlight" and a.note == "first line\nsecond line" and a.quote == "quoted words"
    plain = store.create("S/ch1.pdf", 3, "highlight", [[0.1, 0.43, 0.3, 0.02]], "yellow", "more", note="", user_id=UID)
    assert plain.note == ""
