from dataclasses import replace

from homebase.server import make_app
from tests.conftest import origin_for, signup


async def test_admin_sees_first_run_card_and_can_add_samples(config, aiohttp_client):
    cfg = replace(config, repo_root=config.repo_root)  # hub/, so examples/ is the clone's
    client = await aiohttp_client(make_app(cfg))
    assert (await signup(client, "owner", "1111")).status == 201
    home = await (await client.get("/")).text()
    assert "id='firstRun'" in home and "firstrun.js" in home and "addSamples" in home
    added = await (await client.post("/api/notes/samples", json={}, headers={"Origin": origin_for(client)})).json()
    assert sorted(added["added"]) == ["Sample/about-homebase.md", "Sample/gettysburg-address.md"]
    again = await (await client.post("/api/notes/samples", json={}, headers={"Origin": origin_for(client)})).json()
    assert again["added"] == []
    assert "addSamples" not in await (await client.get("/")).text()  # the library has files now


async def test_first_run_card_is_admin_only(client):
    assert (await signup(client, "owner", "1111")).status == 201
    assert (await signup(client, "guest", "2222")).status == 201
    assert "firstRun" not in await (await client.get("/")).text()
    assert (await client.post("/api/notes/samples", json={}, headers={"Origin": origin_for(client)})).status == 403
