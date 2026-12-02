"""The MCP server with no plugins: agent tokens only, local doors, plain Bearer challenge."""

from dataclasses import replace

from homebase.api_tokens import create_token, load_agent
from homebase.db import Database
from homebase.mcp_server import make_mcp_app
from homebase.notes import NotesStore
from tests.test_mcp_tokens import make_cfg

LOCAL = "127.0.0.1:8811"


def core_cfg(tmp_path):
    return replace(make_cfg(tmp_path), plugins=(), mcp_public_url="", mcp_owner_login="", mcp_on=True,
                   mcp_extra_hosts=())


async def rpc(client, token, method, host=LOCAL):
    headers = {"Host": host, "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}, headers=headers)


async def test_core_mcp_is_off_without_the_flag(tmp_path):
    cfg = replace(core_cfg(tmp_path), mcp_on=False)
    assert not cfg.mcp_enabled


async def test_core_mcp_tokens_local_door_and_plain_challenge(tmp_path, aiohttp_client):
    cfg = core_cfg(tmp_path)
    db = Database(cfg.db_path)
    client = await aiohttp_client(make_mcp_app(cfg, db, NotesStore(cfg.notes_root, cfg.notes_cache_dir)))
    missing = await rpc(client, None, "ping")
    assert missing.status == 401 and missing.headers["WWW-Authenticate"] == "Bearer"
    token = create_token(db, "agent-one")
    assert token.startswith("hbm_") and load_agent(db, "agent-one").doors == frozenset({"loopback"})
    assert (await rpc(client, token, "ping")).status == 200
    listed = await (await rpc(client, token, "tools/list")).json()
    names = {t["name"] for t in listed["result"]["tools"]}
    assert names == {"list_subjects", "search_notes", "get_note"}
    assert (await client.get("/.well-known/oauth-authorization-server", headers={"Host": LOCAL})).status == 404
    assert (await rpc(client, token, "ping", host="evil.example:8811")).status == 403
