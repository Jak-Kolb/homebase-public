"""The socket door: agents on homebox identified by their Unix user, and the egress proxy's check."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from tests.mcp_helpers import LOOPBACK as TAILNET, make_cfg

from homebase import admin_cli
from homebase.api_tokens import (
    TokenError,
    agent_uids,
    create_token,
    load_agent,
    revoke_token,
    set_binding,
    set_scopes,
    set_uid,
    uid_agent,
)
from homebase.approvals import ApprovalStore
from homebase.db import Database
from homebase.mcp_server import make_mcp_app
from homebase.notes import NotesStore

ME = os.getuid()  # the test process stands in for an agent's Unix user


def map_me(db: Database, name: str) -> None:
    """set_uid refuses the hub's own uid (Jak's), which is what the tests run as; map it directly."""
    set_uid(db, name, ME + 1)  # creates the socket-door profile
    with db.transaction() as conn:
        conn.execute("UPDATE mcp_uids SET uid = ? WHERE name = ?", (ME, name))


@pytest.fixture
async def door(tmp_path: Path):
    """The MCP app on a real Unix socket and on TCP, plus a client for each."""
    path = tmp_path / "mcp.sock"
    cfg = make_cfg(tmp_path, mcp_socket=path, egress_uid=ME)
    db = Database(cfg.db_path)
    app = make_mcp_app(cfg, db, NotesStore(cfg.notes_root, cfg.notes_cache_dir))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.UnixSite(runner, str(path)).start()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    port = runner.addresses[-1][1]
    unix = aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(path)))
    tcp = aiohttp.ClientSession()
    yield {"cfg": cfg, "db": db, "app": app, "unix": unix, "tcp": tcp, "tcp_url": f"http://127.0.0.1:{port}"}
    await unix.close()
    await tcp.close()
    await runner.cleanup()
    db.close()


async def rpc(session, method, params=None, url="http://localhost", headers=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return await session.post(url + "/mcp", json=body, headers=headers or {})


async def test_unmapped_unix_user_is_refused(door):
    resp = await rpc(door["unix"], "tools/list")
    assert resp.status == 403
    body = await resp.json()
    assert body["error"] == "unknown_user" and f"mcp-token uid NAME {ME}" in body["error_description"]


async def test_mapped_user_is_its_agent_and_a_copied_token_changes_nothing(door):
    db = door["db"]
    map_me(db, "claude-homebox")
    set_scopes(db, "claude-homebox", ["notes:read", "board:read", "board:write"], granted=True)
    other = create_token(db, "grok-homebox", scopes=["all"])  # another agent's token, with more scopes
    tools = {t["name"] for t in (await (await rpc(door["unix"], "tools/list")).json())["result"]["tools"]}
    with_token = await rpc(door["unix"], "tools/list", headers={"Authorization": f"Bearer {other}"})
    assert {t["name"] for t in (await with_token.json())["result"]["tools"]} == tools  # header ignored
    assert "post_to_board" in tools and "ask_local_llm" not in tools
    post = await rpc(door["unix"], "tools/call", {"name": "post_to_board", "arguments": {
        "channel": "general", "title": "hello", "body": "from the socket"}})
    assert "as claude-homebox" in (await post.json())["result"]["content"][0]["text"]
    assert load_agent(db, "claude-homebox").last_ip == f"uid {ME}"


async def test_socket_door_must_be_in_the_binding(door):
    db = door["db"]
    map_me(db, "claude-homebox")
    set_binding(db, "claude-homebox", ["loopback"])
    resp = await rpc(door["unix"], "tools/list")
    assert resp.status == 403 and (await resp.json())["error"] == "outside_binding"


async def test_socket_serves_only_mcp_and_egress(door):
    map_me(door["db"], "claude-homebox")
    for path in ("/authorize", "/token", "/register", "/.well-known/oauth-authorization-server"):
        assert (await door["unix"].get("http://localhost" + path)).status == 404


async def test_egress_check_only_from_the_proxy_user_over_the_socket(door, tmp_path):
    ask = {"agent": "claude-homebox", "host": "Example.org"}
    first = await (await door["unix"].post("http://localhost/egress/check", json=ask)).json()
    assert first["decision"] == "pending" and first["approval"]
    again = await (await door["unix"].post("http://localhost/egress/check", json=ask)).json()
    assert again == first  # one request, bumped
    store = ApprovalStore(door["db"])
    assert store.get(first["approval"]).asks == 2 and store.get(first["approval"]).subject == "example.org"
    store.decide(first["approval"], "approve", duration="day")
    assert (await (await door["unix"].post("http://localhost/egress/check", json=ask)).json())["decision"] == "allow"
    bad = await door["unix"].post("http://localhost/egress/check", json={"agent": "claude-homebox", "host": "10.0.0.1"})
    assert bad.status == 400 and "IP addresses are never approved" in (await bad.json())["error"]
    # Over TCP there is no Unix user to check, so the proxy's endpoint is never there.
    tcp = await door["tcp"].post(door["tcp_url"] + "/egress/check", json=ask, headers={"Host": TAILNET["Host"]})
    assert tcp.status == 404
    # Another Unix user (here: the proxy uid set to someone else) is refused.
    cfg = replace(door["cfg"], egress_uid=ME + 1)
    app = make_mcp_app(cfg, door["db"], NotesStore(cfg.notes_root, cfg.notes_cache_dir))
    runner = web.AppRunner(app)
    await runner.setup()
    other_path = tmp_path / "other.sock"
    await web.UnixSite(runner, str(other_path)).start()
    async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(other_path))) as session:
        assert (await session.post("http://localhost/egress/check", json=ask)).status == 403
    await runner.cleanup()


def test_set_uid_rules(tmp_path):
    db = Database(tmp_path / "hub.db")
    for bad in (0, ME):
        with pytest.raises(TokenError):
            set_uid(db, "claude-homebox", bad)
    for reserved in ("jak", "claude-ai"):
        with pytest.raises(TokenError):
            set_uid(db, reserved, ME + 1)
    agent = set_uid(db, "claude-homebox", ME + 1)
    assert agent.doors == {"socket"} and agent.scopes == {"notes:read"}
    assert uid_agent(db, ME + 1) == "claude-homebox"
    set_uid(db, "grok-homebox", ME + 1)  # moving a uid to another agent
    assert agent_uids(db) == {"grok-homebox": ME + 1}
    assert revoke_token(db, "grok-homebox")  # a token-less agent can be revoked; its uid goes with it
    assert agent_uids(db) == {} and load_agent(db, "grok-homebox") is None
    with pytest.raises(TokenError):
        set_uid(db, "nobody", None)
    db.close()


def test_admin_cli_uid_and_list(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOMEBASE_DATA_DIR", str(tmp_path / "data"))
    with pytest.raises(SystemExit) as done:
        admin_cli.main(["mcp-token", "uid", "codex-homebox", str(ME + 7)])
    assert done.value.code == 0
    with pytest.raises(SystemExit):
        admin_cli.main(["mcp-token", "list"])
    out = capsys.readouterr().out
    assert f"uid {ME + 7}" in out and "socket" in out
    with pytest.raises(SystemExit) as bad:
        admin_cli.main(["mcp-token", "uid", "codex-homebox", "agent-codex"])
    assert bad.value.code == 1
