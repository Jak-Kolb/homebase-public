"""A second account with Materials access: reads the library, keeps her own highlights,
notes and tutor chat, and gets nothing admin-only (board, uploads, edits, trash)."""

from __future__ import annotations

from dataclasses import replace

from study_hub.auth import Auth, AuthError
from study_hub.db import Database
from study_hub.server import AUTH, make_app
from tests.test_annotations import _upload_pdf
from tests.test_chat import _as, _origin, _stub_server


def _grant(client, username: str, allowed: bool = True) -> None:
    client.server.app[AUTH].set_materials(username, allowed)


async def _note(client, path: str, text: str) -> dict:
    resp = await client.post(
        "/api/notes/annotations",
        json={"path": path, "page": 1, "kind": "note", "rects": [[0.2, 0.3, 0, 0]], "note": text},
        headers=_origin(client),
    )
    assert resp.status == 201
    return (await resp.json())["annotation"]


async def _mine(client, path: str) -> list[dict]:
    resp = await client.get("/api/notes/annotations", params={"path": path})
    assert resp.status == 200
    return (await resp.json())["annotations"]


async def test_reader_needs_a_grant(client):
    await _as(client, "jak", "1111")  # first account: admin
    path = await _upload_pdf(client)
    await _as(client, "alex", "2222")
    assert (await client.get("/notes")).status == 403
    assert (await client.get("/api/notes")).status == 403
    assert (await client.get("/api/notes/raw", params={"path": path})).status == 403
    _grant(client, "alex")
    page = await (await client.get("/notes")).text()
    assert 'class="reader"' in page and 'id="addNotes" hidden' in page and ">admin<" not in page
    assert "href='/notes'>Materials" in page and "/board" not in page
    assert (await client.get("/api/notes")).status == 200
    assert (await client.get("/api/notes/file", params={"path": path})).status == 200
    assert (await client.get("/api/notes/raw", params={"path": path})).status == 200
    assert (await client.get("/api/notes/search", params={"q": "formant"})).status == 200
    _grant(client, "alex", False)
    assert (await client.get("/api/notes")).status == 403


async def test_annotations_are_per_user(client):
    await _as(client, "jak", "1111")
    path = await _upload_pdf(client)
    jak_note = await _note(client, path, "Jak's private note")
    await _as(client, "alex", "2222")
    _grant(client, "alex")
    assert await _mine(client, path) == []  # she doesn't see his
    hers = await _note(client, path, "Alex's note")
    assert [a["note"] for a in await _mine(client, path)] == ["Alex's note"]
    # She can't change or delete his, even by id.
    patched = await client.patch(f"/api/notes/annotations/{jak_note['id']}", json={"note": "hacked"}, headers=_origin(client))
    assert patched.status in (400, 404)
    assert (await client.delete(f"/api/notes/annotations/{jak_note['id']}", headers=_origin(client))).status == 404
    # Her own work.
    assert (await client.patch(f"/api/notes/annotations/{hers['id']}", json={"color": "pink"}, headers=_origin(client))).status == 200

    await _as(client, "jak", "1111")
    mine = await _mine(client, path)
    assert [(a["id"], a["note"]) for a in mine] == [(jak_note["id"], "Jak's private note")]
    assert (await client.delete(f"/api/notes/annotations/{hers['id']}", headers=_origin(client))).status == 404
    await _as(client, "alex", "2222")
    assert [a["color"] for a in await _mine(client, path)] == ["pink"]


async def test_reader_gets_no_admin_routes(client):
    await _as(client, "jak", "1111")
    path = await _upload_pdf(client)
    await _as(client, "alex", "2222")
    _grant(client, "alex")
    o = _origin(client)
    assert (await client.get("/board")).status == 403
    assert (await client.get("/api/board")).status == 403
    assert (await client.post("/api/board", json={"channel": "general", "title": "x", "body": "y"}, headers=o)).status == 403
    assert (await client.post("/api/notes/subjects", json={"name": "Hers"}, headers=o)).status == 403
    assert (await client.put("/api/notes/file", params={"path": "SCI 101/x.md"}, json={"text": "x"}, headers=o)).status == 403
    assert (await client.delete("/api/notes/file", params={"path": path}, headers=o)).status == 403
    form_headers = {"Origin": o["Origin"]}
    resp = await client.post("/api/notes/upload", data={"subject": "SCI 101"}, headers=form_headers)
    assert resp.status == 403
    assert (await client.get("/api/notes/file", params={"path": path})).status == 200  # the file is still there


async def test_tutor_chat_history_is_per_user(config, aiohttp_server, aiohttp_client):
    server, captured = await _stub_server(aiohttp_server)
    client = await aiohttp_client(make_app(replace(config, llm_url=str(server.make_url("/v1/chat/completions")))))
    await _as(client, "jak", "1111")
    await _upload_pdf(client)
    assert (await client.post("/api/chat/notes", json={"message": "jak secret question"}, headers=_origin(client))).status == 200
    await _as(client, "alex", "2222")
    assert (await client.get("/api/chat/notes/history")).status == 404  # no Materials access yet
    _grant(client, "alex")
    hist = await (await client.get("/api/chat/notes/history")).json()
    assert hist["messages"] == [] and hist["notes"]["available"] is True
    assert (await client.post("/api/chat/notes", json={"message": "alex question"}, headers=_origin(client))).status == 200
    sent = [m["content"] for m in captured["requests"][-1]["messages"] if m["role"] == "user"]
    assert "jak secret question" not in " ".join(sent)
    # Clearing hers leaves his.
    assert (await client.delete("/api/chat/notes/history", headers=_origin(client))).status == 200
    await _as(client, "jak", "1111")
    hist = await (await client.get("/api/chat/notes/history")).json()
    assert [m["content"] for m in hist["messages"] if m["role"] == "user"] == ["jak secret question"]


def test_migration_gives_old_highlights_to_the_admin(tmp_path):
    db_path = tmp_path / "hub.db"
    import sqlite3

    raw = sqlite3.connect(db_path)
    raw.executescript(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, pin_salt BLOB NOT NULL,"
        " pin_hash BLOB NOT NULL, is_admin INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);"
        "INSERT INTO users VALUES (1, 'jak', x'00', x'00', 1, 'then'), (2, 'alex', x'00', x'00', 0, 'then');"
        "CREATE TABLE material_annotations (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL, page INTEGER NOT NULL,"
        " kind TEXT NOT NULL, color TEXT NOT NULL DEFAULT 'yellow', rects TEXT NOT NULL, quote TEXT NOT NULL DEFAULT '',"
        " note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
        "INSERT INTO material_annotations (path, page, kind, rects, created_at, updated_at)"
        " VALUES ('S/a.pdf', 1, 'highlight', '[[0.1,0.1,0.2,0.02]]', 'then', 'then');"
    )
    raw.commit()
    raw.close()
    db = Database(db_path)
    with db.connect() as conn:
        assert conn.execute("SELECT user_id FROM material_annotations").fetchone()[0] == 1
        assert {r["username"]: r["materials"] for r in conn.execute("SELECT username, materials FROM users")} == {
            "jak": 0, "alex": 0,
        }
    db.close()
    db = Database(db_path)  # running it again changes nothing
    db.close()


def test_set_materials_unknown_user(config):
    db = Database(config.db_path)
    try:
        auth = Auth(db, config)
        try:
            auth.set_materials("nobody")
        except AuthError as exc:
            assert exc.status == 404
        else:
            raise AssertionError("expected AuthError")
    finally:
        db.close()
