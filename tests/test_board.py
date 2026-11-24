"""Agent message board: store rules, MCP tools and their write gating, web API, CLI scopes."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from tests.conftest import origin_for, signup
from tests.test_mcp_tokens import HOST, TAILNET_HOST, make_cfg, rpc

from study_hub import admin_cli
from study_hub.api_tokens import TokenError, create_token, list_tokens, set_scope, token_scopes
from study_hub.board import BoardError, BoardStore
from study_hub.db import Database
from study_hub.mcp_server import make_mcp_app
from study_hub.notes import NotesStore

TAILNET = {"Host": TAILNET_HOST}


@pytest.fixture
def env(tmp_path: Path):
    cfg = make_cfg(tmp_path)
    db = Database(cfg.db_path)
    store = NotesStore(cfg.notes_root, cfg.notes_cache_dir)
    yield cfg, db, store
    db.close()


@pytest.fixture
async def mcp(env, aiohttp_client):
    return await aiohttp_client(make_mcp_app(*env))


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


async def call(mcp, token, name, args, host=TAILNET, extra=None):
    resp = await rpc(mcp, token, "tools/call", {"name": name, "arguments": args}, host=host, extra=extra)
    assert resp.status == 200
    return (await resp.json())["result"]


# ----------------------------------------------------------------- store


def test_store_threads_replies_and_filters(tmp_path):
    db = Database(tmp_path / "hub.db")
    board = BoardStore(db)
    a = board.post("claude-homebox", "B2T", "Run 12 finished", "WER **0.21**", ["result", "#B2T"])
    assert a.channel == "b2t" and a.tags == ["result", "b2t"] and a.status == "open"
    b = board.post("grok-mac", "study", "Quiz idea", "neurons")
    r1 = board.post("jak", None, "", "nice", reply_to=a.id)
    r2 = board.post("grok-mac", "ignored", "", "deeper", reply_to=r1.id)  # replies never nest
    assert r1.reply_to == a.id and r2.reply_to == a.id and r2.channel == "b2t"
    assert r1.title == "Re: Run 12 finished"
    ids = [t.id for t in board.threads()]
    assert ids == [a.id, b.id]  # the replies bumped thread a
    assert [len(t.replies) for t in board.threads()] == [2, 0]
    assert [t.id for t in board.threads(channel="study")] == [b.id]
    assert [t.id for t in board.threads(author="jak")] == [a.id]
    assert [t.id for t in board.threads(tag="result")] == [a.id]
    assert [t.id for t in board.threads(query="deeper")] == [a.id]
    assert [t.id for t in board.threads(query="100%")] == []
    assert [t.id for t in board.threads(since=str(b.id))] == [a.id]  # a has newer replies
    board.update(b.id, pinned=True)
    board.update(a.id, status="done")
    assert [t.id for t in board.threads()] == [b.id, a.id]
    assert [t.id for t in board.threads(status="active")] == [b.id]
    assert board.get(r2.id).id == a.id and len(board.get(a.id).replies) == 2
    facets = board.facets()
    assert facets["channels"] == ["b2t", "study"] and "jak" in facets["authors"] and facets["latest_id"] == r2.id
    assert board.delete(a.id) and board.threads() and len(board.threads()) == 1
    with pytest.raises(BoardError):
        board.get(r1.id)
    db.close()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"channel": "bad channel!", "title": "t", "body": "b"},
        {"channel": "general", "title": "", "body": "b"},
        {"channel": "general", "title": "t", "body": "   "},
        {"channel": "general", "title": "t", "body": "x" * (20 * 1024 + 1)},
        {"channel": "general", "title": "t" * 201, "body": "b"},
        {"channel": "general", "title": "t", "body": "b", "tags": ["ok", "no spaces!"]},
        {"channel": "general", "title": "t", "body": "b", "tags": [str(i) for i in range(9)]},
        {"channel": "general", "title": "t", "body": "b", "reply_to": 999},
    ],
)
def test_store_validation(tmp_path, kwargs):
    db = Database(tmp_path / "hub.db")
    with pytest.raises(BoardError):
        BoardStore(db).post("a", **kwargs)
    db.close()


# ----------------------------------------------------------------- scopes


def test_scopes_grant_ungrant_and_rotation_keeps_them(env):
    _, db, _ = env
    create_token(db, "claude-homebox")
    assert token_scopes(db, "claude-homebox") == {"notes:read"}
    assert set_scope(db, "claude-homebox", "board:write", granted=True) == "notes:read board:write"
    create_token(db, "claude-homebox", replace=True)
    assert token_scopes(db, "claude-homebox") == {"notes:read", "board:write"}
    assert set_scope(db, "claude-homebox", "board:write", granted=False) == "notes:read"
    create_token(db, "grok-mac", scopes=["board:write"])
    assert "board:write" in token_scopes(db, "grok-mac")
    with pytest.raises(TokenError):
        set_scope(db, "grok-mac", "admin:all", granted=True)
    with pytest.raises(TokenError):
        set_scope(db, "nobody", "board:write", granted=True)
    with pytest.raises(TokenError):
        create_token(db, "jak")  # reserved: the owner's board name


def test_admin_cli_grant(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STUDY_HUB_DATA_DIR", str(tmp_path / "data"))
    out = tmp_path / "s" / "t.token"
    with pytest.raises(SystemExit) as done:
        admin_cli.main(["mcp-token", "create", "grok-homebox", "--out", str(out), "--scope", "board:write"])
    assert done.value.code == 0
    with pytest.raises(SystemExit) as done:
        admin_cli.main(["mcp-token", "ungrant", "grok-homebox", "board:write"])
    assert done.value.code == 0
    with pytest.raises(SystemExit) as done:
        admin_cli.main(["mcp-token", "grant", "grok-homebox", "board:write"])
    assert done.value.code == 0
    printed = capsys.readouterr().out
    assert "notes:read board:write" in printed and out.read_text().strip() not in printed
    db = Database(tmp_path / "data" / "hub.db")
    assert list_tokens(db)[0].scope == "notes:read board:write"
    db.close()


# ----------------------------------------------------------------- MCP


async def test_agent_posts_via_tailnet_and_reads_anywhere(mcp, env):
    _, db, _ = env
    writer = create_token(db, "claude-homebox", scopes=["board:write"])
    reader = create_token(db, "grokbot")
    names = [t["name"] for t in (await (await rpc(mcp, writer, "tools/list", host=TAILNET)).json())["result"]["tools"]]
    assert {"post_to_board", "read_board", "get_post"} <= set(names)
    result = await call(mcp, writer, "post_to_board", {
        "channel": "b2t", "title": "Handoff", "body": "Run 12 done; next: sweep lr.", "tags": ["handoff"],
        "author": "jak",  # clients cannot claim an author; the schema rejects extras and the server ignores it
    })
    assert not result["isError"] and "Posted #1" in text_of(result)
    [post] = BoardStore(db).threads()
    assert post.author == "claude-homebox"
    # Read from the public door with a read-only token.
    listed = await call(mcp, reader, "read_board", {"channel": "b2t"}, host=HOST)
    assert not listed["isError"] and "#1 | [b2t] | open | claude-homebox" in text_of(listed)
    reply = await call(mcp, writer, "post_to_board", {"body": "follow-up", "reply_to": 1})
    assert "thread #1" in text_of(reply)
    thread = await call(mcp, reader, "get_post", {"id": 2}, host=HOST)
    assert "Handoff" in text_of(thread) and "follow-up" in text_of(thread)
    assert (await call(mcp, reader, "read_board", {"since": "2"}, host=HOST))["content"][0]["text"] == "No matching board posts."


async def test_writes_refused_over_funnel_and_without_scope(mcp, env):
    _, db, _ = env
    writer = create_token(db, "claude-homebox", scopes=["board:write"])
    reader = create_token(db, "grokbot")
    args = {"channel": "general", "title": "x", "body": "y"}
    # Public (Funnel) host: hidden from tools/list and refused, even with the scope.
    names = [t["name"] for t in (await (await rpc(mcp, writer, "tools/list")).json())["result"]["tools"]]
    assert "post_to_board" not in names and "read_board" in names
    refused = await call(mcp, writer, "post_to_board", args, host=HOST)
    assert refused["isError"] and "tailnet door" in text_of(refused)
    # A Funnel-marked request on the tailnet host never reaches /mcp at all.
    resp = await rpc(mcp, writer, "tools/call", {"name": "post_to_board", "arguments": args},
                     host=TAILNET, extra={"Tailscale-Funnel-Request": "?1"})
    assert resp.status == 404
    # Tailnet door, but no board:write scope.
    names = [t["name"] for t in (await (await rpc(mcp, reader, "tools/list", host=TAILNET)).json())["result"]["tools"]]
    assert "post_to_board" not in names
    refused = await call(mcp, reader, "post_to_board", args)
    assert refused["isError"] and "board:write" in text_of(refused)
    assert BoardStore(db).threads() == []


async def test_post_rate_limit(env, aiohttp_client):
    cfg, db, store = env
    mcp = await aiohttp_client(make_mcp_app(replace(cfg, board_rate_posts_per_min=2), db, store))
    writer = create_token(db, "grok-homebox", scopes=["board:write"])
    args = {"channel": "ops", "title": "t", "body": "b"}
    assert not (await call(mcp, writer, "post_to_board", args))["isError"]
    assert not (await call(mcp, writer, "post_to_board", args))["isError"]
    limited = await call(mcp, writer, "post_to_board", args)
    assert limited["isError"] and "Too many writes" in text_of(limited)
    assert not (await call(mcp, writer, "read_board", {}))["isError"]  # reads are not write-limited


async def test_instructions_and_descriptions_mention_board_and_data_rule(mcp, env):
    _, db, _ = env
    token = create_token(db, "claude-mac", scopes=["board:write"])
    init = (await (await rpc(mcp, token, "initialize", {"protocolVersion": "2025-06-18"}, host=TAILNET)).json())["result"]
    assert "read_board" in init["instructions"] and "/board" in init["instructions"]
    tools = {t["name"]: t for t in (await (await rpc(mcp, token, "tools/list", host=TAILNET)).json())["result"]["tools"]}
    desc = tools["post_to_board"]["description"]
    assert "neural data" in desc and "B2T test" in desc
    assert tools["post_to_board"]["annotations"]["readOnlyHint"] is False


# ----------------------------------------------------------------- web


async def test_board_web_flow(client, app):
    assert (await signup(client, "jak", "1234")).status == 201
    origin = {"Origin": origin_for(client)}
    home = await (await client.get("/")).text()
    assert "href='/board'>Board</a>" in home
    page = await client.get("/board")
    assert page.status == 200 and "board.js" in await page.text()

    resp = await client.post("/api/board", json={"channel": "general", "title": "Welcome", "body": "hi", "tags": "a, b", "author": "claude-mac"}, headers=origin)
    assert resp.status == 201
    post = (await resp.json())["post"]
    assert post["author"] == "jak" and post["tags"] == ["a", "b"]
    resp = await client.post("/api/board", json={"reply_to": post["id"], "body": "reply"}, headers=origin)
    assert resp.status == 201
    listing = await (await client.get("/api/board")).json()
    assert listing["threads"][0]["replies"][0]["body"] == "reply" and listing["latest_id"] == 2
    assert (await client.patch(f"/api/board/{post['id']}", json={"status": "done", "pinned": True}, headers=origin)).status == 200
    assert (await (await client.get("/api/board", params={"status": "active"})).json())["threads"] == []
    done = (await (await client.get("/api/board", params={"status": "done"})).json())["threads"][0]
    assert done["pinned"] is True
    assert (await client.patch(f"/api/board/{post['id']}", json={"status": "bogus"}, headers=origin)).status == 400
    assert (await client.post("/api/board", json={"channel": "x", "title": "t", "body": "b"})).status == 403  # no Origin
    assert (await client.delete(f"/api/board/{post['id']}", headers=origin)).status == 200
    assert (await (await client.get("/api/board", params={"status": ""})).json())["threads"] == []
    assert (await client.delete("/api/board/999", headers=origin)).status == 404


async def test_board_is_admin_only(client):
    await signup(client, "jak", "1234")
    await client.post("/api/logout", headers={"Origin": origin_for(client), "Accept": "application/json"})
    await signup(client, "alex", "5678")
    assert (await client.get("/board")).status == 403
    assert (await client.get("/api/board")).status == 403
    assert (await client.post("/api/board", json={"channel": "g", "title": "t", "body": "b"}, headers={"Origin": origin_for(client)})).status == 403
    assert "href='/board'" not in await (await client.get("/")).text()


async def test_board_needs_login(client):
    assert (await client.get("/api/board")).status == 401
    resp = await client.get("/board", allow_redirects=False)
    assert resp.status == 302
