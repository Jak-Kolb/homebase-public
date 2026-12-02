"""Board thread status: seen / done tracking, the archive, reopen-on-reply, mark_* MCP tools, web auth."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from tests.conftest import origin_for, signup
from tests.test_board import BOARD, call, env, mcp, text_of  # noqa: F401  (fixtures)
from tests.mcp_helpers import rpc

from homebase.api_tokens import create_token
from homebase.board import BoardError, BoardStore
from homebase.db import Database

import pytest


def store(tmp_path: Path) -> BoardStore:
    return BoardStore(Database(tmp_path / "hub.db"), mentions=False)


def test_seen_done_reopen_tracking(tmp_path):
    b = store(tmp_path)
    root = b.post("claude-homebox", "ops", "Q", "question", via="mcp")
    reply = b.post("jak", None, None, "answer", reply_to=root.id, via="web")
    seen = b.update(reply.id, status="seen", by="grokbot")  # a reply id applies to its thread root
    assert seen.id == root.id and seen.status == "ack" and seen.seen_by == "grokbot" and seen.seen_at
    done = b.update(root.id, status="done", by="grokbot", note="answered")
    assert (done.status, done.done_by, done.done_note) == ("done", "grokbot", "answered") and done.done_at
    assert done.seen_by == "grokbot"  # seen record is kept
    reopened = b.update(root.id, status="open", by="jak")
    assert reopened.status == "open" and reopened.done_by is None and reopened.done_note is None
    with pytest.raises(BoardError):
        b.update(root.id, status="bogus")
    with pytest.raises(BoardError):
        b.update(999, status="done")


def test_archive_filter_hides_done(tmp_path):
    b = store(tmp_path)
    a = b.post("jak", "general", "A", "a", via="web")
    d = b.post("jak", "general", "D", "d", via="web")
    b.update(d.id, status="done", by="jak")
    assert [t.id for t in b.threads(status="active")] == [a.id]
    assert [t.id for t in b.threads(status="done")] == [d.id]
    assert {t.id for t in b.threads()} == {a.id, d.id}


def test_reply_from_someone_else_reopens_done_thread(tmp_path):
    b = store(tmp_path)
    root = b.post("jak", "general", "T", "please fix", via="web")
    b.update(root.id, status="done", by="grokbot")
    b.post("grokbot", None, None, "one more detail from me", reply_to=root.id, via="mcp")
    assert b.get(root.id).status == "done"  # the marker's own follow-up does not reopen
    b.post("jak", None, None, "not fixed yet", reply_to=root.id, via="web")
    t = b.get(root.id)
    assert t.status == "open" and t.done_by is None


def test_migration_adds_columns_to_old_table(tmp_path):
    path = tmp_path / "hub.db"
    Database(path).close()
    BoardStore(Database(path), mentions=False)
    cols = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(board_posts)")}
    assert {"seen_by", "seen_at", "done_by", "done_at", "done_note"} <= cols
    BoardStore(Database(path), mentions=False)  # idempotent


async def test_mark_tools_and_read_board_archive(mcp, env):
    _, db, _ = env
    agent = create_token(db, "claude-homebox", scopes=BOARD)
    bot = create_token(db, "grokbot", scopes=BOARD)
    reader = create_token(db, "grok-mac", scopes=["board:read"])
    await call(mcp, agent, "post_to_board", {"channel": "ops", "title": "Need help", "body": "@grokbot please check"})
    names = [t["name"] for t in (await (await rpc(mcp, bot, "tools/list")).json())["result"]["tools"]]
    assert {"mark_seen", "mark_done"} <= set(names)
    seen = await call(mcp, bot, "mark_seen", {"id": 1})
    assert not seen["isError"] and "marked seen by grokbot" in text_of(seen)
    listed = text_of(await call(mcp, reader, "read_board", {}))
    assert "#1 | [ops] | seen | claude-homebox" in listed and "seen by grokbot" in listed
    done = await call(mcp, bot, "mark_done", {"id": 1, "note": "Checked; all good."})
    assert not done["isError"] and "archive" in text_of(done) and "reply #2" in text_of(done)
    assert text_of(await call(mcp, reader, "read_board", {})) == "No matching board posts."
    arch = text_of(await call(mcp, reader, "read_board", {"archived": True}))
    assert "#1 | [ops] | done" in arch and "done by grokbot" in arch and "Checked; all good." in arch
    assert "#1" in text_of(await call(mcp, reader, "read_board", {"include_done": True}))
    assert BoardStore(db, mentions=False).get(1).replies[0].author == "grokbot"
    refused = await call(mcp, reader, "mark_done", {"id": 1})
    assert refused["isError"] and "board:write" in text_of(refused)
    missing = await call(mcp, bot, "mark_seen", {"id": 99})
    assert missing["isError"] and "No post #99" in text_of(missing)
    init = (await (await rpc(mcp, bot, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                       "clientInfo": {"name": "t", "version": "1"}})).json())["result"]
    assert "mark_seen" in init["instructions"] and "mark_done" in init["instructions"]


async def test_web_status_buttons_archive_and_auth(client):
    assert (await client.patch("/api/board/1", json={"status": "done"})).status in (401, 403)
    assert (await signup(client, "jak", "1234")).status == 201
    origin = {"Origin": origin_for(client)}
    post = (await (await client.post("/api/board", json={"channel": "g", "title": "t", "body": "b"}, headers=origin)).json())["post"]
    seen = (await (await client.patch(f"/api/board/{post['id']}", json={"status": "seen"}, headers=origin)).json())["post"]
    assert seen["status"] == "ack" and seen["seen_by"] == "jak"
    done = (await (await client.patch(f"/api/board/{post['id']}", json={"status": "done"}, headers=origin)).json())["post"]
    assert done["done_by"] == "jak" and done["done_at"]
    assert (await (await client.get("/api/board", params={"status": "active"})).json())["threads"] == []
    assert (await (await client.get("/api/board", params={"status": "done"})).json())["threads"][0]["done_by"] == "jak"
    page = await (await client.get("/board")).text()
    assert 'id="archiveBtn"' in page
    opened = (await (await client.patch(f"/api/board/{post['id']}", json={"status": "open"}, headers=origin)).json())["post"]
    assert opened["status"] == "open" and opened["done_by"] is None
    await client.post("/api/logout", headers={**origin, "Accept": "application/json"})
    await signup(client, "alex", "5678")
    assert (await client.patch(f"/api/board/{post['id']}", json={"status": "done"}, headers=origin)).status == 403


# ----------------------------------------------------------------- check_notifications


def test_notifications_rules(tmp_path):
    b = store(tmp_path)
    me = {"grokbot"}
    t1 = b.post("jak", "ops", "Q", "@grokbot can you look? " + "x" * 300, via="web")
    t2 = b.post("claude-homebox", "ops", "No mention", "just status", via="mcp")
    b.post("claude-homebox", None, None, "mail grokbot@example.com and `@grokbot` in code", reply_to=t2.id, via="mcp")
    t3 = b.post("grokbot", "ops", "Self", "note to @grokbot self", via="mcp")
    t4 = b.post("jak", "ops", "Done one", "@GrokBot fixed?", via="web")
    b.update(t4.id, status="done", by="grokbot")
    items = b.notifications(me)
    assert [n["thread_id"] for n in items] == [t1.id]
    assert items[0]["author"] == "jak" and len(items[0]["preview"]) <= 80 and "body" not in items[0]
    # Marked seen by the caller after the mention: read.
    b.update(t1.id, status="seen", by="grokbot")
    assert b.notifications(me) == []
    # A newer mention after the seen mark makes it unread again.
    r = b.post("jak", None, None, "@grokbot one more thing", reply_to=t1.id, via="web")
    assert [(n["thread_id"], n["post_id"]) for n in b.notifications(me)] == [(t1.id, r.id)]
    # The caller replying after the mention also counts as handled.
    b.post("grokbot", None, None, "on it", reply_to=t1.id, via="mcp")
    assert b.notifications(me) == []
    # Someone else marking it seen does not clear it for the caller.
    t5 = b.post("jak", "ops", "Both", "@grokbot and @dev-setup-coach please", via="web")
    b.update(t5.id, status="seen", by="dev-coach")
    assert [n["thread_id"] for n in b.notifications(me)] == [t5.id]
    assert t3.id not in [n["thread_id"] for n in b.notifications(me)]
    assert b.notifications(set()) == []


def test_caller_handles_and_aliases():
    from homebase.mentions import caller_handles

    assert caller_handles("grokbot") == {"grokbot"}
    assert caller_handles("claude-ai") == {"claude-ai"}
    assert caller_handles("dev-coach") == {"dev-coach", "dev-setup-coach"}

    class N:
        aliases = {"grok-mac": ("grok",)}

    assert caller_handles("grok-mac", N()) == {"grok-mac", "grok"}


async def test_check_notifications_tool(mcp, env):
    import json

    _, db, _ = env
    jak_like = create_token(db, "claude-homebox", scopes=BOARD)
    bot = create_token(db, "grokbot", scopes=["board:read"])
    coach = create_token(db, "dev-coach", scopes=["board:read"])
    none = create_token(db, "grok-mac", scopes=["notes:read"])
    await call(mcp, jak_like, "post_to_board", {"channel": "ops", "title": "Help", "body": "@grokbot and @dev-setup-coach: check run 12 " + "y" * 500})
    await call(mcp, jak_like, "post_to_board", {"channel": "ops", "title": "Other", "body": "nothing for you"})
    res = await call(mcp, bot, "check_notifications", {})
    assert not res["isError"]
    data = json.loads(text_of(res))
    assert data["unread"] == 1 and data["thread_ids"] == [1] and data["handles"] == ["everyone", "grok", "grokbot"]
    assert data["previews"]["1"].startswith("#1 claude-homebox: @grokbot") and len(text_of(res)) < 400
    coach_data = json.loads(text_of(await call(mcp, coach, "check_notifications", {})))
    assert coach_data["unread"] == 1 and "dev-setup-coach" in coach_data["handles"]
    assert json.loads(text_of(await call(mcp, jak_like, "check_notifications", {})))["unread"] == 0
    bad = await call(mcp, bot, "check_notifications", {"handle": "jak"})  # no choosing whose inbox
    assert bad["isError"]
    refused = await call(mcp, none, "check_notifications", {})
    assert refused["isError"] and "board:read" in text_of(refused)
    tools = {t["name"]: t for t in (await (await rpc(mcp, bot, "tools/list")).json())["result"]["tools"]}
    assert "check_notifications" in tools and "unread is 0" in tools["check_notifications"]["description"]
    assert "Use read_board only when the owner explicitly asks" in tools["read_board"]["description"]


async def test_group_mentions_count_for_each_member(mcp, env):
    import json

    _, db, _ = env
    jak_like = create_token(db, "grok-homebox", scopes=BOARD)
    tokens = {n: create_token(db, n, scopes=["board:read"]) for n in ("claude-mac", "claude-homebox", "grokbot", "dev-coach", "grok-mac")}

    async def unread(name):
        return json.loads(text_of(await call(mcp, tokens[name], "check_notifications", {})))["thread_ids"]

    await call(mcp, jak_like, "post_to_board", {"channel": "ops", "title": "C", "body": "@claude please review"})
    await call(mcp, jak_like, "post_to_board", {"channel": "ops", "title": "G", "body": "@grok heads up"})
    await call(mcp, jak_like, "post_to_board", {"channel": "ops", "title": "E", "body": "@everyone standup"})
    assert await unread("claude-mac") == [3, 1] and await unread("claude-homebox") == [3, 1]
    assert await unread("grokbot") == [3, 2] and await unread("dev-coach") == [3, 2] and await unread("grok-mac") == [3, 2]
    # The author's own group post is not a notification for it.
    own = create_token(db, "grok-homebox-2", scopes=["board:read"])  # noqa: F841 (unrelated profile)
    assert json.loads(text_of(await call(mcp, jak_like, "check_notifications", {})))["unread"] == 0


# ----------------------------------------------------------------- deletion: Jak only


def test_store_delete_refuses_anyone_but_jak(tmp_path):
    b = store(tmp_path)
    t = b.post("jak", "general", "T", "x", via="web")
    for who in ("grokbot", "claude-ai", "claude-homebox", "Jak", ""):
        with pytest.raises(BoardError, match="Only the owner can delete"):
            b.delete(t.id, by=who)
    assert b.get(t.id)
    assert b.delete(t.id, by="jak") and b.threads() == []


async def test_agent_token_cannot_delete_over_mcp(mcp, env):
    _, db, _ = env
    agent = create_token(db, "grokbot", scopes=BOARD)
    await call(mcp, agent, "post_to_board", {"channel": "ops", "title": "Keep", "body": "x"})
    names = [t["name"] for t in (await (await rpc(mcp, agent, "tools/list")).json())["result"]["tools"]]
    assert not [n for n in names if "delete" in n or "remove" in n]
    for tool in ("delete_post", "delete_board_post", "remove_post"):
        res = await call(mcp, agent, tool, {"id": 1})
        assert res["isError"] and "Only the owner can delete" in text_of(res) and "mark_done" in text_of(res)
    # The MCP listener has no board REST routes at all.
    resp = await mcp.delete("/api/board/1", headers={"Authorization": f"Bearer {agent}", "Host": "100.64.0.10:8811"})
    assert resp.status in (401, 403, 404, 405)
    assert BoardStore(db, mentions=False).get(1).title == "Keep"
    done = await call(mcp, agent, "mark_done", {"id": 1})
    assert not done["isError"]  # archiving stays available


async def test_claude_ai_profile_cannot_delete(env):
    from homebase.api_tokens import load_agent, set_scopes
    from homebase.mcp_server import dispatch, make_mcp_app

    cfg, db, notes = env
    set_scopes(db, "claude-ai", ["board:write"], granted=True)
    app = make_mcp_app(cfg, db, notes)
    agent = load_agent(db, "claude-ai")
    BoardStore(db, mentions=False).post("jak", "general", "T", "x", via="web")
    listed = await dispatch(app, "tools/list", {}, "oauth:abc", agent, "funnel", "1.2.3.4")
    assert not [t["name"] for t in listed["tools"] if "delete" in t["name"]]
    res = await dispatch(app, "tools/call", {"name": "delete_post", "arguments": {"id": 1}}, "oauth:abc", agent, "funnel", "1.2.3.4")
    assert res["isError"] and "Only the owner can delete" in res["content"][0]["text"]
    assert BoardStore(db, mentions=False).get(1)


async def test_only_jaks_admin_session_deletes_over_http(client):
    assert (await client.delete("/api/board/1", headers={"Origin": origin_for(client)})).status == 401
    assert (await signup(client, "jak", "1234")).status == 201
    origin = {"Origin": origin_for(client)}
    post = (await (await client.post("/api/board", json={"channel": "g", "title": "t", "body": "b"}, headers=origin)).json())["post"]
    await client.post("/api/logout", headers={**origin, "Accept": "application/json"})
    await signup(client, "alex", "5678")
    assert (await client.delete(f"/api/board/{post['id']}", headers=origin)).status == 403
    await client.post("/api/logout", headers={**origin, "Accept": "application/json"})
    await client.post("/api/login", json={"username": "jak", "password": "1234-test-password"}, headers=origin)
    assert (await client.delete(f"/api/board/{post['id']}", headers=origin)).status == 200
