from __future__ import annotations

from tests.conftest import origin_for, login, signup


async def test_signup_login_and_first_user_is_admin(client):
    created = await signup(client, "Jak", "1234")
    assert created.status == 201
    body = await created.json()
    assert body["user"]["username"] == "jak"
    assert body["user"]["is_admin"] is True

    me = await client.get("/api/me")
    assert me.status == 200
    assert (await me.json())["username"] == "jak"

    await client.post(
        "/api/logout",
        headers={"Origin": str(client.make_url("/")).rstrip("/"), "Content-Type": "application/json"},
        json={},
    )
    assert (await client.get("/api/me")).status == 401

    second = await signup(client, "sam", "5678")
    assert second.status == 201
    assert (await second.json())["user"]["is_admin"] is False

    await client.post(
        "/api/logout",
        headers={"Origin": str(client.make_url("/")).rstrip("/"), "Content-Type": "application/json"},
        json={},
    )
    again = await login(client, "jak", "1234")
    assert again.status == 200
    assert (await client.get("/api/me")).status == 200


async def _invite_signup(client, username, password, invite=None):
    from homebase.server import AUTH

    token = invite if invite is not None else client.server.app[AUTH].create_invite()
    return await client.post("/api/signup", json={"username": username, "password": password, "invite": token},
                             headers={"Origin": origin_for(client), "Content-Type": "application/json"})


async def test_rejects_bad_username_and_short_password(client):
    assert (await signup(client, "owner", "1111")).status == 201
    assert (await _invite_signup(client, "ab", "long enough password")).status == 400
    assert (await _invite_signup(client, "Has Space", "long enough password")).status == 400
    assert (await _invite_signup(client, "ok_user", "short")).status == 400
    assert (await _invite_signup(client, "ok_user", "x" * 300)).status == 400


async def test_web_signup_needs_a_valid_unused_invite(client):
    resp = await _invite_signup(client, "first", "long enough password", invite="whatever")
    assert resp.status == 403 and "create-owner" in (await resp.json())["error"]
    assert (await signup(client, "owner", "1111")).status == 201
    assert (await _invite_signup(client, "guest", "long enough password", invite="not-a-real-one")).status == 403
    from homebase.server import AUTH

    token = client.server.app[AUTH].create_invite(["materials"])
    assert (await _invite_signup(client, "guest", "long enough password", invite=token)).status == 201
    assert (await _invite_signup(client, "guest2", "long enough password", invite=token)).status == 403
    guest = client.server.app[AUTH].get_user_by_name("guest")
    assert not guest.is_admin and guest.access == {"materials"}


async def test_old_pin_accounts_still_sign_in(client):
    from homebase.auth import hash_pin
    from homebase.server import AUTH, DB

    assert (await signup(client, "owner", "1111")).status == 201
    salt, digest = hash_pin("4321")
    with client.server.app[DB].connect() as conn:
        conn.execute("INSERT INTO users (username, pin_salt, pin_hash, is_admin, created_at, access) "
                     "VALUES ('old', ?, ?, 0, 'then', 'tools')", (salt, digest))
    resp = await client.post("/api/login", json={"username": "old", "pin": "4321"},
                             headers={"Origin": origin_for(client), "Content-Type": "application/json"})
    assert resp.status == 200 and client.server.app[AUTH].get_user_by_name("old").access == {"tools"}


async def test_duplicate_username(client):
    assert (await signup(client, "alice", "1111")).status == 201
    # isolate the next signup (still logged in as alice otherwise, which is fine)
    taken = await signup(client, "Alice", "2222")
    assert taken.status == 409


async def test_wrong_pin(client):
    await signup(client, "bob", "1111")
    await client.post(
        "/api/logout",
        headers={"Origin": str(client.make_url("/")).rstrip("/"), "Content-Type": "application/json"},
        json={},
    )
    bad = await login(client, "bob", "9999")
    assert bad.status == 401
    assert "Invalid" in (await bad.json())["error"]


def test_old_database_keeps_todays_access(tmp_path):
    import sqlite3

    from homebase.db import Database

    path = tmp_path / "hub.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, pin_salt BLOB NOT NULL, "
        "pin_hash BLOB NOT NULL, is_admin INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, "
        "materials INTEGER NOT NULL DEFAULT 0);"
        "INSERT INTO users VALUES (1, 'owner', x'00', x'00', 1, 'then', 0), (2, 'reader', x'00', x'00', 0, 'then', 1),"
        " (3, 'player', x'00', x'00', 0, 'then', 0);"
    )
    conn.commit()
    conn.close()
    db = Database(path)
    with db.connect() as c:
        access = {r["username"]: r["access"] for r in c.execute("SELECT username, access FROM users")}
    db.close()
    assert access == {"owner": "", "reader": "materials tools ask", "player": "tools ask"}
