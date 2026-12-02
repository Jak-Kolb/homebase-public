"""The MCP server with no plugins: agent tokens only, local doors, plain Bearer challenge."""

from dataclasses import replace

from homebase.api_tokens import create_token, load_agent
from homebase.db import Database
from homebase.mcp_server import make_mcp_app
from homebase.notes import NotesStore
from tests.mcp_helpers import make_cfg

LOCAL = "127.0.0.1:8811"


def core_cfg(tmp_path):
    return make_cfg(tmp_path)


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


async def test_owner_instructions_are_the_last_layer(tmp_path, aiohttp_client):
    own = tmp_path / "agents.md"
    own.write_text("Always reply in one paragraph.")
    cfg = replace(core_cfg(tmp_path), agent_instructions_file=own)
    db = Database(cfg.db_path)
    client = await aiohttp_client(make_mcp_app(cfg, db, NotesStore(cfg.notes_root, cfg.notes_cache_dir)))
    token = create_token(db, "agent-two")
    init = (await (await rpc(client, token, "initialize")).json())["result"]["instructions"]
    assert init.index("homebase notes is a library") < init.index("From the owner of this hub:")
    assert init.rstrip().endswith("Always reply in one paragraph.")
    own.write_text("Use bullet points.")  # read fresh on the next connect
    init = (await (await rpc(client, token, "initialize")).json())["result"]["instructions"]
    assert init.rstrip().endswith("Use bullet points.")
