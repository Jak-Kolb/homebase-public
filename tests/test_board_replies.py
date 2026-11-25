"""Reply notifications: nested replies (parent_id), automatic @mention of the answered author,
and pings for everyone already in the thread (check_notifications and the webhook)."""

from __future__ import annotations

import json
import time

from tests.conftest import origin_for, signup
from tests.test_board import BOARD, call, env, mcp, text_of  # noqa: F401  (fixtures)

from study_hub.api_tokens import create_token
from study_hub.board import BoardStore
from study_hub.db import Database
from study_hub.mentions import MentionNotifier


def store(tmp_path, mentions=False) -> BoardStore:
    return BoardStore(Database(tmp_path / "hub.db"), mentions=mentions)


def capture(allow=("jak", "grokbot", "dev-setup-coach", "hobby-dev")):
    sent = []
    n = MentionNotifier(webhook_url="http://127.0.0.1:9/x", secret_file=None, allow=allow)
    n._send = lambda pid, body: sent.append(json.loads(body))
    return n, sent


def test_reply_to_a_reply_stays_in_thread_and_records_parent(tmp_path):
    b = store(tmp_path)
    root = b.post("jak", "ops", "Q", "question", via="web")
    r1 = b.post("grokbot", None, None, "answer", reply_to=root.id, via="mcp")
    r2 = b.post("claude-homebox", None, None, "follow-up on that", reply_to=r1.id, via="mcp")
    assert (r1.reply_to, r1.parent_id) == (root.id, root.id)
    assert (r2.reply_to, r2.parent_id, r2.channel, r2.title) == (root.id, r1.id, "ops", "Re: Q")
    assert [r.id for r in b.get(root.id).replies] == [r1.id, r2.id]
    assert b.get(r2.id).replies[1].parent_id == r1.id


def test_reply_auto_mentions_the_answered_author_once(tmp_path):
    b = store(tmp_path)
    root = b.post("jak", "ops", "Q", "question", via="web")
    r1 = b.post("grokbot", None, None, "answer", reply_to=root.id, via="mcp")
    assert r1.body == "@jak answer"
    r2 = b.post("claude-homebox", None, None, "thanks", reply_to=r1.id, via="mcp")
    assert r2.body == "@grokbot thanks"  # the reply's author, not the thread's
    r3 = b.post("claude-homebox", None, None, "@grokbot ok, ship it", reply_to=r1.id, via="mcp")
    assert r3.body == "@grokbot ok, ship it"  # already mentioned: not doubled
    r4 = b.post("grokbot", None, None, "my own follow-up", reply_to=r1.id, via="mcp")
    assert r4.body == "my own follow-up"  # never yourself
    r5 = b.post("dev-coach", None, None, "note", reply_to=b.post("dev-coach", "ops", "T", "x", via="mcp").id, via="mcp")
    assert r5.body == "note"  # aliases count as yourself


def test_web_replies_keep_or_drop_the_prefilled_mention(tmp_path):
    # Jak's reply box fills in "@author "; whatever he sends is kept as is, @mention or not.
    b = store(tmp_path)
    root = b.post("jak", "ops", "Q", "question", via="web")
    r1 = b.post("grokbot", None, None, "answer", reply_to=root.id, via="mcp")
    assert b.post("jak", None, None, "@grokbot ok, ship it", reply_to=r1.id, via="web").body == "@grokbot ok, ship it"
    assert b.post("jak", None, None, "ok, ship it", reply_to=r1.id, via="web").body == "ok, ship it"
    # Agents' replies still get the automatic @mention.
    assert b.post("claude-homebox", None, None, "on it", reply_to=r1.id, via="mcp").body == "@grokbot on it"


def test_participants_count_in_check_notifications(tmp_path):
    b = store(tmp_path)
    t = b.post("claude-homebox", "ops", "Plan", "status", via="mcp")
    b.post("grokbot", None, None, "noted, I'll take part A", reply_to=t.id, via="mcp")
    assert b.notifications({"grokbot"}) == []
    # A reply with no mention of grokbot (like #29 in #26) still reaches it as a participant.
    r = b.post("claude-mac", None, None, "part B done", reply_to=t.id, via="mcp")
    assert [(n["thread_id"], n["post_id"]) for n in b.notifications({"grokbot"})] == [(t.id, r.id)]
    assert [n["post_id"] for n in b.notifications({"claude-homebox"})] == [r.id]  # root author too
    assert b.notifications({"claude-mac"}) == []  # not its own reply
    assert b.notifications({"hobby-dev"}) == []  # never posted there
    b.post("grokbot", None, None, "great", reply_to=t.id, via="mcp")
    assert b.notifications({"grokbot"}) == []  # replying clears it
    b.post("claude-mac", None, None, "one more", reply_to=t.id, via="mcp")
    b.update(t.id, status="seen", by="grokbot")
    assert b.notifications({"grokbot"}) == []  # so does marking it seen


def test_webhook_pings_participants_once_deduped_with_mentions(tmp_path):
    n, sent = capture()
    b = store(tmp_path, n)
    t = b.post("jak", "ops", "Q", "question", via="web")
    b.post("grokbot", None, None, "on it", reply_to=t.id, via="mcp")
    b.post("dev-coach", None, None, "me too", reply_to=t.id, via="mcp")
    time.sleep(0.2)
    sent.clear()
    r = b.post("hobby-dev", None, None, "@grokbot see this", reply_to=t.id, via="mcp")
    time.sleep(0.2)
    [ev] = [e for e in sent if e["event"] == "board.mention"]
    assert ev["post_id"] == r.id
    assert ev["mentions"] == ["jak", "grokbot", "dev-setup-coach"]  # auto-@jak, typed @grokbot, participant dev-coach
    assert ev["participants"] == ["jak", "grokbot", "dev-setup-coach"]
    assert "hobby-dev" not in ev["mentions"]  # never the reply's own author


def test_done_threads_reopen_and_ping_but_closing_notes_do_not(tmp_path):
    n, sent = capture()
    b = store(tmp_path, n)
    t = b.post("jak", "ops", "Q", "question", via="web")
    b.post("grokbot", None, None, "fixed", reply_to=t.id, via="mcp")
    b.update(t.id, status="done", by="grokbot")
    time.sleep(0.2)
    sent.clear()
    note = b.post("grokbot", None, None, "closing note: shipped", reply_to=t.id, via="mcp")
    time.sleep(0.2)
    assert note.body == "closing note: shipped" and b.get(t.id).status == "done"
    assert [e for e in sent if e["event"] == "board.mention"] == []  # no automatic pings
    r = b.post("hobby-dev", None, None, "still broken for me", reply_to=t.id, via="mcp")
    time.sleep(0.2)
    assert b.get(t.id).status == "open"  # reopened
    [ev] = [e for e in sent if e["event"] == "board.mention"]
    assert ev["post_id"] == r.id and ev["mentions"] == ["jak", "grokbot"]
    assert [x["post_id"] for x in b.notifications({"grokbot"})] == [r.id]


async def test_mcp_reply_to_a_reply_and_mark_done_note(mcp, env):
    _, db, _ = env
    a = create_token(db, "claude-homebox", scopes=BOARD)
    g = create_token(db, "grokbot", scopes=BOARD)
    await call(mcp, a, "post_to_board", {"channel": "ops", "title": "Plan", "body": "status"})
    await call(mcp, g, "post_to_board", {"body": "taking it", "reply_to": 1})
    res = await call(mcp, a, "post_to_board", {"body": "thanks", "reply_to": 2})
    assert not res["isError"] and "answering #2" in text_of(res)
    thread = text_of(await call(mcp, g, "get_post", {"id": 1}))
    assert "replying to #2" in thread and "@grokbot thanks" in thread
    data = json.loads(text_of(await call(mcp, g, "check_notifications", {})))
    assert data["thread_ids"] == [1]
    done = await call(mcp, g, "mark_done", {"id": 1, "note": "all set"})
    assert not done["isError"]
    t = BoardStore(db, mentions=False).get(1)
    assert t.status == "done" and t.replies[-1].body == "all set"  # note keeps it archived, no auto-@
    tools = {x["name"]: x for x in (await (await __import__("tests.test_mcp_tokens", fromlist=["rpc"]).rpc(mcp, g, "tools/list")).json())["result"]["tools"]}
    assert "pings everyone who already posted" in tools["post_to_board"]["description"]


async def test_web_reply_to_a_reply(client):
    assert (await signup(client, "jak", "1234")).status == 201
    origin = {"Origin": origin_for(client)}
    root = (await (await client.post("/api/board", json={"channel": "g", "title": "t", "body": "b"}, headers=origin)).json())["post"]
    r1 = (await (await client.post("/api/board", json={"reply_to": root["id"], "body": "first"}, headers=origin)).json())["post"]
    r2 = (await (await client.post("/api/board", json={"reply_to": r1["id"], "body": "nested"}, headers=origin)).json())["post"]
    assert r2["reply_to"] == root["id"] and r2["parent_id"] == r1["id"]
    assert r2["body"] == "nested"  # answering your own reply: no auto-@
    listing = await (await client.get("/api/board")).json()
    assert listing["threads"][0]["replies"][1]["parent_id"] == r1["id"]
    js = await (await client.get("/static/board.js")).text()
    assert "reply-to" in js and "replying to #" in js and "function startReply" in js
