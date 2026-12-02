from tests.conftest import origin_for, signup

from homebase.server import AUTH


def _hdr(client):
    return {"Origin": origin_for(client), "Content-Type": "application/json"}


async def test_admin_toggles_access_and_it_is_enforced(client):
    assert (await signup(client, "owner", "1111")).status == 201
    assert (await (await client.get("/access")).text()).count("access.js") == 1
    invite = await (await client.post("/api/invites", json={"access": []}, headers=_hdr(client))).json()
    assert "/signup?invite=" in invite["url"]
    token = invite["url"].split("invite=")[1]
    await client.post("/api/logout", json={}, headers=_hdr(client))
    made = await client.post("/api/signup", json={"username": "guest", "password": "guest password!", "invite": token},
                             headers=_hdr(client))
    assert made.status == 201
    # new accounts start with nothing
    assert (await client.get("/api/tools/demo/store")).status == 403
    assert (await (await client.get("/api/tools")).json())["tools"] == []
    assert (await client.get("/notes")).status in (302, 403) or "Materials" not in await (await client.get("/")).text()
    assert (await client.get("/access")).status == 403
    # the admin turns tools on
    auth = client.server.app[AUTH]
    auth.set_access("guest", "tools", True)
    assert (await client.get("/api/tools/demo/store")).status == 200
    assert (await client.post("/api/chat/demo", json={"message": "hi"}, headers=_hdr(client))).status == 403


async def test_access_api_is_admin_only_and_validates(client):
    assert (await signup(client, "owner", "1111")).status == 201
    assert (await signup(client, "guest", "2222")).status == 201  # helper logs in as guest now
    assert (await client.get("/api/access")).status == 403
    assert (await client.patch("/api/access/guest", json={"area": "board", "allowed": True}, headers=_hdr(client))).status == 403
