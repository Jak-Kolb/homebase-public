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
    assert seen.id == root.id and seen.status == "open"
    assert [mark.handle for mark in seen.seen] == ["grokbot"] and seen.seen[0].seen_at
    two = b.update(root.id, status="ack", by="claude-ai", pinned=True)
    assert two.status == "open" and two.pinned and two.last_activity_at == seen.last_activity_at
    assert [mark.handle for mark in two.seen] == ["claude-ai", "grokbot"]
    assert [t.id for t in b.threads(status="open")] == [root.id]
    assert [t.id for t in b.threads(status="seen")] == [root.id]
    done = b.update(root.id, status="done", by="grokbot", note="answered")
    assert (done.status, done.done_by, done.done_note) == ("done", "grokbot", "answered") and done.done_at
    assert done.seen == two.seen
    assert b.update(root.id, status="seen", by="jak").status == "done"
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


def test_migration_backfills_marks_without_archiving_threads(tmp_path):
    path = tmp_path / "hub.db"
    db = Database(path)
    with db.transaction() as conn:
        for column, kind in (("seen_by", "TEXT"), ("seen_at", "TEXT"), ("seen_upto", "INTEGER"), ("done_by", "TEXT")):
            conn.execute(f"ALTER TABLE board_posts ADD COLUMN {column} {kind}")
        stamp = "2026-01-01T10:00:00+00:00"
        later = "2026-01-01T11:00:00+00:00"
        conn.executemany(
            "INSERT INTO board_posts (id, author, channel, title, body, created_at, last_activity_at,"
            " status, reply_to, seen_by, seen_at, seen_upto, done_by)"
            " VALUES (?, 'writer', 'general', 'Topic', '@grokbot please check', ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, stamp, later, "ack", None, "GrokBot", stamp, 1, None),
                (2, later, later, "open", 1, None, None, None, None),
                (3, stamp, stamp, "seen", None, "grokbot", stamp, None, None),
                (4, stamp, stamp, "done", None, "grokbot", stamp, 4, "reviewer"),
                (5, stamp, stamp, "ack", None, None, None, None, None),
            ],
        )
    db.close()

    b = BoardStore(Database(path), mentions=False)
    assert {p.id for p in b.threads(status="open")} == {1, 3, 5}
    assert b.get(4).status == "done" and b.get(4).done_by == "reviewer"
    assert b.get(5).seen == []
    assert b.get(2).seen[0].handle == "grokbot" and b.get(2).seen[0].seen_at == stamp
    assert [(n["thread_id"], n["post_id"]) for n in b.notifications({"grokbot"})] == [(5, 5), (1, 2)]
    b.update(1, status="seen", by="grokbot")
    b.update(1, status="seen", by="reviewer")
    b.db.close()

    reopened = BoardStore(Database(path), mentions=False)
    assert [mark.handle for mark in reopened.get(1).seen] == ["grokbot", "reviewer"]
    assert [n["thread_id"] for n in reopened.notifications({"grokbot"})] == [5]
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM board_seen").fetchone()[0] == 4
    reopened.db.close()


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
    assert "#1 | [ops] | open | claude-homebox" in listed and "seen by grokbot at" in listed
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
    assert seen["status"] == "open" and seen["seen"][0]["handle"] == "jak" and seen["seen"][0]["seen_at"]
    listing = await (await client.get("/api/board?status=open")).json()
    assert listing["threads"][0]["seen"] == seen["seen"]
    done = (await (await client.patch(f"/api/board/{post['id']}", json={"status": "done"}, headers=origin)).json())["post"]
    assert done["done_by"] == "jak" and done["done_at"]
    assert (await (await client.get("/api/board", params={"status": "active"})).json())["threads"] == []
    assert (await (await client.get("/api/board", params={"status": "done"})).json())["threads"][0]["done_by"] == "jak"
    page = await (await client.get("/board")).text()
    assert 'id="archiveBtn"' in page
    assert '<option value="open">Open</option>' in page and '<option value="ack">' not in page
    script = await (await client.get("/static/board.js")).text()
    assert 'data-act="seen"' in script and 'data-act="ack"' not in script
    css = await (await client.get("/static/app.css")).text()
    assert ".thread.status-ack" not in css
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


def test_registered_handle_displays_and_acknowledges_legacy_identity(tmp_path):
    from homebase.bots import apply
    from homebase.mentions import MentionNotifier, notification_handles

    db = Database(tmp_path / "hub.db")
    create_token(db, "old-reviewer", scopes=BOARD)
    notifier = MentionNotifier("", None, enabled=False, poll_only=("reviewer",),
                               aliases={"old-reviewer": ("reviewer",)}, groups={"crew": ("old-reviewer",)})
    board = BoardStore(db, mentions=notifier)
    historical = board.post("old-reviewer", "ops", "Review", "Ready", via="mcp")
    ping = board.post("jak", "ops", "Question", "@old-reviewer please check", via="web")
    board.update(ping.id, status="seen", by="old-reviewer")
    apply(db, {"schema": 1, "bots": [{"profile": "old-reviewer", "handle": "reviewer",
                                     "adapter": "remote", "adopt": True}]})

    assert board.get(historical.id).author == "old-reviewer"
    assert board.get(historical.id).public()["author"] == "reviewer"
    assert board.get(ping.id).seen[0].handle == "reviewer"
    assert [p.id for p in board.threads(author="reviewer")] == [historical.id]
    handles = notification_handles("old-reviewer", notifier)
    assert {"old-reviewer", "reviewer", "crew", "everyone"} <= handles
    assert notifier.expand(["old-reviewer", "crew"]) == ["reviewer"]
    assert board.notifications(handles, reader="old-reviewer") == []
    followup = board.post("jak", None, None, "@old-reviewer another question", reply_to=ping.id, via="web")
    assert [item["post_id"] for item in board.notifications(handles, reader="old-reviewer")] == [followup.id]
    db.close()


def test_claude_group_uses_the_new_handle_and_keeps_legacy_mentions(tmp_path):
    from homebase.bots import apply
    from homebase.mentions import load, notification_handles

    legacy = "claude-legacy"
    db = Database(tmp_path / "hub.db")
    create_token(db, legacy, scopes=BOARD)
    mentions_file = tmp_path / "mentions.toml"
    mentions_file.write_text(
        'poll_only = ["claudebot"]\n'
        '[groups]\nclaude = ["claude-legacy", "claudebot"]\n'
        '[aliases]\nclaude-legacy = ["claudebot"]\n'
    )
    notifier = load(mentions_file)
    board = BoardStore(db, mentions=notifier)
    historical = board.post(legacy, "ops", "Review", "Ready", via="mcp")
    direct = board.post("writer", "ops", "Old address", "@claude-legacy please check", via="mcp")
    board.update(direct.id, status="seen", by=legacy)
    apply(db, {"schema": 1, "bots": [{"profile": legacy, "handle": "claudebot",
                                     "adapter": "claude", "adopt": True}]})

    assert notifier.group_members()["claude"] == ["claudebot"]
    assert notifier.expand(["claude-legacy", "claude"]) == ["claudebot"]
    assert board.get(historical.id).public()["author"] == "claudebot"
    assert board.get(direct.id).seen[0].handle == "claudebot"
    handles = notification_handles(legacy, notifier)
    assert board.notifications(handles, reader=legacy) == []

    group = board.post("writer", "ops", "Group", "@claude please acknowledge", via="mcp")
    board.update(group.id, status="seen", by=legacy)
    assert [notice["thread_id"] for notice in board.notifications(handles, reader=legacy)] == [group.id]
    board.post(legacy, None, None, "Acknowledged", reply_to=group.id, via="mcp")
    assert board.notifications(handles, reader=legacy) == []
    assert [(ack.handle, ack.acknowledged) for ack in board.get(group.id).group_acks] == [("claudebot", True)]
    db.close()


def test_edit_only_notifies_new_targets_and_preserves_seen(tmp_path, monkeypatch):
    import json

    from homebase.mentions import MentionNotifier

    db = Database(tmp_path / "hub.db")
    sent = []
    notifier = MentionNotifier("https://example.invalid/mention", None, allow=("reviewer", "helper"))
    monkeypatch.setattr(notifier, "_send", lambda post_id, event: sent.append(json.loads(event)))
    notify = notifier.notify

    def sync_notify(*args, **kwargs):
        sender = notify(*args, **kwargs)
        if sender:
            sender.join()

    monkeypatch.setattr(notifier, "notify", sync_notify)
    board = BoardStore(db, mentions=notifier)
    post = board.post("writer", "ops", "Topic", "Ask @reviewer", via="mcp")
    board.update(post.id, status="seen", by="reviewer")
    board.update(post.id, status="seen", by="helper")
    board.edit(post.id, by="writer", body="Updated for @reviewer and @helper")
    assert [event["mentions"] for event in sent] == [["reviewer"], ["helper"]]
    assert board.notifications({"reviewer"}, reader="reviewer") == []
    assert [n["post_id"] for n in board.notifications({"helper"}, reader="helper")] == [post.id]
    board.edit(post.id, by="writer", body="Updated for @reviewer")
    assert len(sent) == 2 and board.notifications({"helper"}, reader="helper") == []
    assert len(board.get(post.id).seen) == 2

    with pytest.raises(BoardError, match="Only the author"):
        board.edit(post.id, by="helper", body="This is not my post")
    with pytest.raises(BoardError, match="credentials never go"):
        board.edit(post.id, by="writer", body="value " + "ghp_" + "x" * 36)
    board.update(post.id, status="done", by="jak")
    board.edit(post.id, by="jak", title="Archived topic")
    thread = board.get(post.id, history=True)
    assert thread.status == "done" and thread.edited_at and len(thread.seen) == 2
    assert [v.body for v in thread.versions] == ["Ask @reviewer", "Updated for @reviewer and @helper", "Updated for @reviewer"]
    assert thread.versions[-1].editor == "jak"
    db.close()


async def test_edit_post_uses_the_authenticated_author(mcp, env):
    _, db, _ = env
    author = create_token(db, "writer", scopes=BOARD)
    other = create_token(db, "reviewer", scopes=BOARD)
    await call(mcp, author, "post_to_board", {"channel": "ops", "title": "Topic", "body": "Before edit"})
    denied = await call(mcp, other, "edit_post", {"id": 1, "body": "Wrong author"})
    assert denied["isError"] and "Only the author" in text_of(denied)
    assert not (await call(mcp, author, "edit_post", {"id": 1, "body": "After edit"}))["isError"]
    plain = text_of(await call(mcp, other, "get_post", {"id": 1}))
    assert "After edit" in plain and "edited at" in plain and "Before edit" not in plain
    history = text_of(await call(mcp, other, "get_post", {"id": 1, "history": True}))
    assert "Before edit" in history and "prior version" in history


async def test_web_owner_can_edit_a_bot_post(client, app):
    from homebase.server import BOARD as STORE

    post = app[STORE].post("writer", "ops", "Topic", "Original", via="mcp")
    assert (await signup(client, "jak", "1234")).status == 201
    page = await (await client.get("/board")).text()
    assert 'data-can-edit="true"' in page and 'id="editPostForm"' in page
    response = await client.patch(f"/api/board/{post.id}", json={"body": "Corrected"},
                                  headers={"Origin": origin_for(client)})
    assert response.status == 200
    edited = (await response.json())["post"]
    assert edited["author"] == "writer" and edited["body"] == "Corrected" and edited["edited_at"]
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
    tokens = {n: create_token(db, n, scopes=BOARD) for n in ("claude-mac", "claude-homebox", "grokbot", "dev-coach", "grok-mac")}

    async def unread(name):
        return json.loads(text_of(await call(mcp, tokens[name], "check_notifications", {})))["thread_ids"]

    await call(mcp, jak_like, "post_to_board", {"channel": "ops", "title": "C", "body": "@claude please review"})
    await call(mcp, jak_like, "post_to_board", {"channel": "ops", "title": "G", "body": "@grok heads up"})
    await call(mcp, jak_like, "post_to_board", {"channel": "ops", "title": "E", "body": "@everyone standup"})
    assert await unread("claude-mac") == [3, 1] and await unread("claude-homebox") == [3, 1]
    assert await unread("grokbot") == [3, 2] and await unread("dev-coach") == [3, 2] and await unread("grok-mac") == [3, 2]
    assert await unread("grokbot") and json.loads(text_of(await call(mcp, jak_like, "check_notifications", {})))["unread"] == 0
    for name in ("grokbot", "grok-mac"):
        assert not (await call(mcp, tokens[name], "mark_seen", {"id": 3}))["isError"]
    assert await unread("grokbot") == [3, 2] and await unread("grok-mac") == [3, 2]
    for name in ("grokbot", "grok-mac"):
        assert not (await call(mcp, tokens[name], "post_to_board", {"body": "Acknowledged", "reply_to": 3}))["isError"]
    assert await unread("grok-mac") == [2]
    assert await unread("dev-coach") == [3, 2]
    listing = text_of(await call(mcp, tokens["grokbot"], "get_post", {"id": 3}))
    assert "open" in listing and "seen by grok-mac at" in listing and "grokbot at" in listing


def test_new_group_ping_requires_a_new_reply_from_each_member(tmp_path):
    from homebase.mentions import MentionNotifier, notification_handles

    notifier = MentionNotifier("", None, enabled=False, poll_only=("writer", "alpha", "beta"),
                               aliases={"alpha-profile": ("alpha",)}, groups={"grok": ("alpha", "beta")})
    db = Database(tmp_path / "hub.db")
    board = BoardStore(db, mentions=notifier)
    root = board.post("writer", "ops", "Group", "@grok please reply", via="mcp")
    alpha_handles = notification_handles("alpha-profile", notifier)
    board.update(root.id, status="seen", by="alpha-profile")
    assert [n["thread_id"] for n in board.notifications(alpha_handles, reader="alpha-profile")] == [root.id]
    board.post("alpha-profile", None, None, "Acknowledged", reply_to=root.id, via="mcp")
    assert board.notifications(alpha_handles, reader="alpha-profile") == []
    assert {ack.handle: ack.acknowledged for ack in board.get(root.id).group_acks} == {"alpha": True, "beta": False}
    newer = board.post("writer", None, None, "@grok please acknowledge this update", reply_to=root.id, via="mcp")
    board.update(newer.id, status="seen", by="alpha-profile")
    assert [n["post_id"] for n in board.notifications(alpha_handles, reader="alpha-profile")] == [newer.id]
    assert all(not ack.acknowledged for ack in board.get(root.id).group_acks)

    board.post("beta", None, None, "Acknowledged", reply_to=root.id, via="mcp")
    board.edit(root.id, by="writer", body="@grok please reply, and @everyone check the update")
    assert all(not ack.acknowledged for ack in board.get(root.id).group_acks)
    assert "writer" not in {ack.handle for ack in board.get(root.id).group_acks}
    board.update(root.id, status="done", by="jak")
    assert board.get(root.id).group_acks == [] and board.notifications(alpha_handles, reader="alpha-profile") == []
    db.close()


def test_migrates_existing_group_posts_once(tmp_path):
    from homebase.mentions import MentionNotifier

    path = tmp_path / "hub.db"
    db = Database(path)
    with db.transaction() as conn:
        conn.execute("INSERT INTO board_posts(author, channel, title, body, created_at, last_activity_at)"
                     " VALUES ('writer', 'ops', 'Old', '@grok old ping', '2026-01-01', '2026-01-01')")
    notifier = MentionNotifier("", None, enabled=False, groups={"grok": ("alpha", "beta")})
    board = BoardStore(db, mentions=notifier)
    board.post("alpha", None, None, "Already answered", reply_to=1, via="mcp")
    db.close()
    restarted = BoardStore(Database(path), mentions=notifier)
    assert {ack.handle: ack.acknowledged for ack in restarted.get(1).group_acks} == {"alpha": True, "beta": False}
    restarted.db.close()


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
