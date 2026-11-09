from __future__ import annotations

from tests.conftest import signup


def _origin(client) -> dict[str, str]:
    return {
        "Origin": str(client.make_url("/")).rstrip("/"),
        "Content-Type": "application/json",
    }


async def _as(client, username: str, pin: str):
    # The test client shares a cookie jar, so log out first.
    await client.post("/api/logout", headers=_origin(client), json={})
    resp = await signup(client, username, pin)
    if resp.status == 409:
        from tests.conftest import login

        resp = await login(client, username, pin)
    assert resp.status in {200, 201}


async def test_unauthenticated_tool_redirects_to_login(client):
    resp = await client.get("/t/demo/", allow_redirects=False)
    assert resp.status == 302
    assert "/login" in resp.headers["Location"]
    assert "next=" in resp.headers["Location"]


async def test_unauthenticated_api_is_401(client):
    assert (await client.get("/api/tools")).status == 401
    assert (await client.get("/api/tools/demo/store")).status == 401
    assert (await client.get("/api/chat/demo/history")).status == 401


async def test_store_isolated_between_users(client):
    await _as(client, "alice", "1111")
    put_a = await client.put(
        "/api/tools/demo/store",
        json={"keys": {"demo-key": "alice-progress"}},
        headers=_origin(client),
    )
    assert put_a.status == 200
    got_a = await (await client.get("/api/tools/demo/store")).json()
    assert got_a["keys"]["demo-key"] == "alice-progress"

    await _as(client, "bob", "2222")
    got_b = await (await client.get("/api/tools/demo/store")).json()
    assert got_b["keys"] == {}
    put_b = await client.put(
        "/api/tools/demo/store",
        json={"keys": {"demo-key": "bob-progress"}},
        headers=_origin(client),
    )
    assert put_b.status == 200
    got_b = await (await client.get("/api/tools/demo/store")).json()
    assert got_b["keys"]["demo-key"] == "bob-progress"

    await client.post("/api/logout", headers=_origin(client), json={})
    from tests.conftest import login

    await login(client, "alice", "1111")
    got_a = await (await client.get("/api/tools/demo/store")).json()
    assert got_a["keys"]["demo-key"] == "alice-progress"
    assert "bob-progress" not in got_a["keys"].values()


async def test_html_injection_seeds_that_users_store(client):
    await _as(client, "alice", "1111")
    await client.put(
        "/api/tools/demo/store",
        json={"keys": {"demo-key": "seed-alice"}},
        headers=_origin(client),
    )
    page = await client.get("/t/demo/")
    assert page.status == 200
    html = await page.text()
    assert "storage_shim.js" in html
    assert "data-tool-id=\"demo\"" in html
    assert "seed-alice" in html
    assert 'id="study-hub-store"' in html

    await _as(client, "bob", "2222")
    page_b = await client.get("/t/demo/")
    html_b = await page_b.text()
    assert "seed-alice" not in html_b
    assert "storage_shim.js" in html_b


async def test_static_asset_and_placeholder(client):
    await _as(client, "alice", "1111")
    js = await client.get("/t/demo/app.js")
    assert js.status == 200
    assert "demo-key" in await js.text()

    listed = await (await client.get("/api/tools")).json()
    ids = {t["id"] for t in listed["tools"]}
    assert ids == {"demo", "future_app"}

    placeholder = await client.get("/t/future_app/")
    assert placeholder.status == 200
    text = await placeholder.text()
    assert "not mounted yet" in text.lower()


async def test_chat_without_a_gateway_does_not_record_history(client):
    await _as(client, "alice", "1111")
    posted = await client.post(
        "/api/chat/demo",
        json={"message": "hello"},
        headers=_origin(client),
    )
    assert posted.status in {502, 504}
    assert "error" in await posted.json()
    hist = await (await client.get("/api/chat/demo/history")).json()
    assert hist["messages"] == []


async def test_rejects_path_escape_and_dotfiles(client):
    await _as(client, "alice", "1111")
    assert (await client.get("/t/demo/../tool.toml")).status in {404, 400}
    assert (await client.get("/t/demo/.git/config")).status == 404
