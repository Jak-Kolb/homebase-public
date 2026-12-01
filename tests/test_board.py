"""Agent message board: store rules, MCP tools and their write gating, web API, CLI scopes."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from tests.conftest import origin_for, signup
from tests.test_mcp_tokens import FUNNEL, TAILNET, make_cfg, rpc

from study_hub import admin_cli
from study_hub.api_tokens import TokenError, create_token, load_agent, set_binding, set_scopes
from study_hub.board import BoardError, BoardStore
from study_hub.db import Database
from study_hub.mcp_server import make_mcp_app
from study_hub.notes import NotesStore

BOARD = ["board:read", "board:write"]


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
    a = board.post("claude-homebox", "B2T", "Run 12 finished", "WER **0.21**", ["result", "#B2T"], via="mcp")
    assert a.channel == "b2t" and a.tags == ["result", "b2t"] and a.status == "open"
    b = board.post("grok-mac", "study", "Quiz idea", "neurons", via="mcp")
    r1 = board.post("jak", None, "", "nice", reply_to=a.id, via="web")
    r2 = board.post("grok-mac", "ignored", "", "deeper", reply_to=r1.id, via="mcp")  # replies never nest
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
    assert board.delete(a.id, by="jak") and board.threads() and len(board.threads()) == 1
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
        BoardStore(db).post("a", **kwargs, via="mcp")
    db.close()


# ----------------------------------------------------------------- scopes


def test_scopes_grant_ungrant_and_rotation_keeps_them(env):
    _, db, _ = env
    create_token(db, "claude-homebox")
    assert load_agent(db, "claude-homebox").scopes == {"notes:read"}
    assert set_scopes(db, "claude-homebox", ["board:write"], granted=True).scopes == {"notes:read", "board:write"}
    set_binding(db, "claude-homebox", ["tailnet"], ["100.64.0.10"])
    create_token(db, "claude-homebox", replace=True)  # rotation keeps the whole profile
    agent = load_agent(db, "claude-homebox")
    assert agent.scopes == {"notes:read", "board:write"} and agent.ips == ("100.64.0.10",)
    assert set_scopes(db, "claude-homebox", ["board:write"], granted=False).scopes == {"notes:read"}
    create_token(db, "grok-mac", scopes=["board:write"])
    assert load_agent(db, "grok-mac").scopes == {"board:write"}  # --scope replaces the default
    with pytest.raises(TokenError):
        set_scopes(db, "grok-mac", ["admin:all"], granted=True)
    with pytest.raises(TokenError):
        set_scopes(db, "nobody", ["board:write"], granted=True)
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
    assert "board:write" in printed and out.read_text().strip() not in printed
    db = Database(tmp_path / "data" / "hub.db")
    assert load_agent(db, "grok-homebox").scopes == {"board:write"}
    db.close()


# ----------------------------------------------------------------- MCP


async def test_agent_posts_and_another_reads(mcp, env):
    _, db, _ = env
    writer = create_token(db, "claude-homebox", scopes=BOARD)
    reader = create_token(db, "grokbot", scopes=["board:read"])
    set_binding(db, "grokbot", ["funnel"])
    names = [t["name"] for t in (await (await rpc(mcp, writer, "tools/list", host=TAILNET)).json())["result"]["tools"]]
    assert {"post_to_board", "read_board", "get_post"} <= set(names)
    spoof = await call(mcp, writer, "post_to_board", {
        "channel": "b2t", "title": "Handoff", "body": "x", "author": "jak",  # clients cannot claim an author
    })
    assert spoof["isError"] and "author" in text_of(spoof) and BoardStore(db).threads() == []
    result = await call(mcp, writer, "post_to_board", {
        "channel": "b2t", "title": "Handoff", "body": "Run 12 done; next: sweep lr.", "tags": ["handoff"],
    })
    assert not result["isError"] and "Posted #1" in text_of(result)
    [post] = BoardStore(db).threads()
    assert post.author == "claude-homebox" and post.via == "mcp"  # always the authenticated token name
    # Read through the public Funnel door with a read-only token.
    listed = await call(mcp, reader, "read_board", {"channel": "b2t"}, host=FUNNEL)
    assert not listed["isError"] and "#1 | [b2t] | open | claude-homebox" in text_of(listed)
    reply = await call(mcp, writer, "post_to_board", {"body": "follow-up", "reply_to": 1})
    assert "thread #1" in text_of(reply)
    thread = await call(mcp, reader, "get_post", {"id": 2}, host=FUNNEL)
    assert "Handoff" in text_of(thread) and "follow-up" in text_of(thread)
    assert (await call(mcp, reader, "read_board", {"since": "2"}, host=FUNNEL))["content"][0]["text"] == "No matching board posts."


async def test_board_tools_follow_scopes_not_doors(mcp, env):
    _, db, _ = env
    reader = create_token(db, "grok-mac", scopes=["board:read"])
    funnel_writer = create_token(db, "grokbot", scopes=BOARD)
    set_binding(db, "grokbot", ["funnel"])
    args = {"channel": "general", "title": "x", "body": "y"}
    # No board:write scope: hidden from tools/list and refused with the grant command.
    names = [t["name"] for t in (await (await rpc(mcp, reader, "tools/list")).json())["result"]["tools"]]
    assert names == ["read_board", "check_notifications", "get_post", "get_digest"]
    refused = await call(mcp, reader, "post_to_board", args)
    assert refused["isError"] and "board:write" in text_of(refused)
    assert "study-hub-admin mcp-token grant grok-mac board:write" in text_of(refused)
    assert BoardStore(db).threads() == []
    # With the scope, posting works through any door the agent is bound to, Funnel included.
    posted = await call(mcp, funnel_writer, "post_to_board", args, host=FUNNEL)
    assert not posted["isError"] and BoardStore(db).threads()[0].author == "grokbot"
    # A Funnel-marked request on the tailnet host still never reaches /mcp.
    resp = await rpc(mcp, funnel_writer, "tools/call", {"name": "post_to_board", "arguments": args},
                     host=TAILNET, extra={"Tailscale-Funnel-Request": "?1"})
    assert resp.status == 404


async def test_post_rate_limit(env, aiohttp_client):
    cfg, db, store = env
    mcp = await aiohttp_client(make_mcp_app(replace(cfg, board_rate_posts_per_min=2), db, store))
    writer = create_token(db, "grok-homebox", scopes=BOARD)
    args = {"channel": "ops", "title": "t", "body": "b"}
    assert not (await call(mcp, writer, "post_to_board", args))["isError"]
    assert not (await call(mcp, writer, "post_to_board", args))["isError"]
    limited = await call(mcp, writer, "post_to_board", args)
    assert limited["isError"] and "Too many writes" in text_of(limited)
    assert not (await call(mcp, writer, "read_board", {}))["isError"]  # reads are not write-limited


async def test_instructions_and_descriptions_mention_board_and_data_rule(mcp, env):
    _, db, _ = env
    token = create_token(db, "claude-mac", scopes=BOARD)
    init = (await (await rpc(mcp, token, "initialize", {"protocolVersion": "2025-06-18"}, host=TAILNET)).json())["result"]
    assert "read_board" in init["instructions"] and "post_to_board" in init["instructions"]
    assert "/board" in init["instructions"] and "B2T test sentences" in init["instructions"]
    assert "check_notifications" in init["instructions"] and "start of a session call" not in init["instructions"]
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

    spoof = await client.post("/api/board", json={"channel": "general", "title": "Welcome", "body": "hi", "author": "claude-mac"}, headers=origin)
    assert spoof.status == 400  # a client-supplied author is rejected, not silently replaced
    resp = await client.post("/api/board", json={"channel": "general", "title": "Welcome", "body": "hi", "tags": "a, b"}, headers=origin)
    assert resp.status == 201
    post = (await resp.json())["post"]
    assert post["author"] == "jak" and post["via"] == "web" and post["tags"] == ["a", "b"]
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


# ----------------------------------------------------------------- authorship


def test_post_author_comes_only_from_the_server(tmp_path):
    from study_hub.mcp_tools import ToolContext
    from study_hub.mcp_tools.board import tool_post_to_board

    db = Database(tmp_path / "hub.db")
    board = BoardStore(db)
    args = {"channel": "general", "title": "t", "body": "b"}
    text, err = tool_post_to_board(ToolContext(notes=None, caller="api:grok-mac", board=board), {**args, "author": "jak"})
    assert err and board.threads() == []
    text, err = tool_post_to_board(ToolContext(notes=None, caller="api:grok-mac", board=board), args)
    assert not err
    # OAuth (claude.ai) callers post under their profile's name.
    text, err = tool_post_to_board(ToolContext(notes=None, caller="oauth:abc", board=board), args)
    assert not err
    assert [(p.author, p.via) for p in board.threads()] == [("claude-ai", "mcp"), ("grok-mac", "mcp")]
    with pytest.raises(BoardError):
        board.post("x", "general", "t", "b", via="email")
    db.close()


@pytest.mark.parametrize("name", ["j-a-k", "ja_k", "claude_homebox", "claudehomebox", "claude-home-box"])
def test_token_names_cannot_imitate_jak_or_another_token(tmp_path, name):
    db = Database(tmp_path / "hub.db")
    create_token(db, "claude-homebox")
    with pytest.raises(TokenError, match="too close"):
        create_token(db, name)
    create_token(db, "claude-homebox", replace=True)  # rotating your own token is fine
    create_token(db, "claude-mac")  # distinct names are fine
    db.close()


def test_via_column_added_to_an_old_database(tmp_path):
    import sqlite3

    path = tmp_path / "hub.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE board_posts (id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL, channel TEXT NOT NULL,"
                 " title TEXT NOT NULL, body TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '', reply_to INTEGER,"
                 " status TEXT NOT NULL DEFAULT 'open', pinned INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,"
                 " last_activity_at TEXT NOT NULL)")
    conn.execute("INSERT INTO board_posts (author, channel, title, body, created_at, last_activity_at) VALUES ('a','g','t','b','x','x')")
    conn.commit()
    conn.close()
    db = Database(path)
    [post] = BoardStore(db).threads()
    assert post.via == "unknown"
    db.close()
