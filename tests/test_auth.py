from __future__ import annotations

from tests.conftest import login, signup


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


async def test_rejects_bad_username_and_pin(client):
    assert (await signup(client, "ab", "1234")).status == 400
    assert (await signup(client, "Has Space", "1234")).status == 400
    assert (await signup(client, "ok_user", "12")).status == 400
    assert (await signup(client, "ok_user", "12ab")).status == 400
    assert (await signup(client, "ok_user", "12345")).status == 400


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
