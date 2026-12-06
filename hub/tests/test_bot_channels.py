import json
from dataclasses import replace

import pytest

from homebase import api_tokens, bots, channels, mcp_tools, plugins
from homebase.bot_runner import export_bundle, remove_bundle
from homebase.db import Database
from homebase.mcp_server import dispatch, make_mcp_app
from homebase.notes import NotesStore
from tests.mcp_helpers import make_cfg


@pytest.fixture
def mailbox(tmp_path, monkeypatch):
    # Only restore ACTIVE after this test activates homebase.channels; SCOPES/DOORS isolate automatically.
    monkeypatch.setattr(plugins, "ACTIVE", plugins.ACTIVE)
    cfg = replace(make_cfg(tmp_path), plugins=("homebase.channels",), mcp_audit_log=tmp_path / "audit.log")
    db = Database(cfg.db_path)
    app = make_mcp_app(cfg, db, NotesStore(cfg.notes_root, cfg.notes_cache_dir))
    rows = [{"handle": n, "profile": n, "adapter": "codex"} for n in ("writer", "reader", "worker", "outside")]
    rows[2]["senders"] = ["writer", "reader"]
    bots.apply(db, {"schema": 1, "bots": rows})
    for who in ("writer", "reader", "outside"):
        api_tokens.set_scopes(db, who, [channels.SEND], granted=True)
    api_tokens.set_scopes(db, "worker", [channels.REPLY], granted=True)

    async def call(who, action, **args):
        result = await dispatch(app, "tools/call", {"name": action, "arguments": args}, "unix:" + who,
                                api_tokens.load_agent(db, who), "socket", "fixture")
        return result["content"][0]["text"], result["isError"]

    yield db, app, call, cfg
    db.close()


async def test_access_retry_and_independent_cursors(mailbox):
    db, app, call, cfg = mailbox
    args = {"bot": "worker", "text": "fixture request", "request_id": "attempt-1"}
    assert (await call("outside", "message_bot", **args))[1]
    assert (await call("writer", "message_bot", **args)) == ("Queued message #1.", False)
    assert (await call("writer", "message_bot", **args)) == ("Queued message #1.", False)
    assert (await call("writer", "message_bot", **dict(args, text="different")))[1]
    assert (await call("writer", "receive_channel"))[1]
    assert json.loads((await call("worker", "receive_channel"))[0])[0]["id"] == 1
    assert json.loads((await call("worker", "receive_channel", id=1))[0])["text"] == args["text"]
    assert not (await call("worker", "reply_on_channel", id=1, text="fixture response", final=False))[1]
    for who in ("reader", "writer"):
        assert "fixture response" in (await call(who, "check_bot_reply", id=1, bot="worker"))[0]
        assert (await call(who, "read_bot_inbox", bot="worker")) == ("No unread replies.", False)
    assert not (await call("worker", "reply_on_channel", id=1, text="finished"))[1]
    assert (await call("worker", "reply_on_channel", id=1, text="duplicate"))[1]
    assert "fixture request" not in cfg.mcp_audit_log.read_text()
    api_tokens.set_scopes(db, "writer", [channels.SEND], granted=False)
    assert (await call("writer", "read_bot_inbox", bot="worker"))[1]


async def test_context_matches_dispatch_and_preserves_user_files(mailbox, tmp_path):
    db, app, _, _ = mailbox
    agent = api_tokens.load_agent(db, "outside")
    result = await dispatch(app, "initialize", {}, "unix:outside", agent, "socket", "fixture")
    text = result["instructions"]
    assert "@outside" in text and "get_post" in text and "mark_done" not in text
    row = bots.profile(db, "outside")
    dest = tmp_path / "bundle"
    export_bundle(dest, row, text)
    export_bundle(dest, row, text)
    assert (dest / "AGENTS.md").read_text() == text
    assert (dest / "AGENTS.md").stat().st_mode & 0o777 == 0o600
    (dest / "AGENTS.md").write_text("owner edit")
    with pytest.raises(ValueError):
        remove_bundle(dest)
    (dest / "AGENTS.md").write_text(text)
    remove_bundle(dest)
    remove_bundle(dest)
    assert not dest.exists()


def test_concurrent_retries_allocate_a_single_id_and_keep_unread_history(mailbox):
    from concurrent.futures import ThreadPoolExecutor

    db, _, _, _ = mailbox
    def send(key, store):
        with store.transaction() as conn:
            return channels.enqueue(conn, "worker", "writer", {"text": "fixture", "request_id": key})
    other = Database(db.path)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(send, "same", store) for store in (db, other)]
            assert [j.result() for j in jobs] == ["Queued message #1."] * 2
        with db.transaction() as conn:
            channels.reply(conn, "worker", {"id": 1, "text": "reply"})
            conn.execute("UPDATE channel_messages SET closed=1")
            channels.read(conn, "worker", "writer")
        assert send("second", other) == "Queued message #2."
        with db.transaction() as conn:
            assert "reply" in channels.read(conn, "worker", "reader", 1)
        assert send("third", db) == "Queued message #3."
        with db.connect() as conn:
            assert conn.execute("SELECT count(*) FROM channel_messages WHERE id=1").fetchone()[0] == 0
    finally:
        other.close()


def test_channel_scopes_are_isolated_across_configs_and_excluded_from_grant_all(tmp_path, monkeypatch):
    monkeypatch.setattr(plugins, "ACTIVE", plugins.ACTIVE)
    plugins.load((), activate=True)
    # Non-activating load must not leak channel scopes into the active config.
    reg = plugins.load(("homebase.channels",))
    assert channels.SEND not in api_tokens.SCOPES and channels.REPLY not in api_tokens.SCOPES
    assert "message_bot" in mcp_tools.load_tools(reg)

    # Activating channels makes the scopes available, but 'all' never auto-grants opt-in channel scopes.
    plugins.load(("homebase.channels",), activate=True)
    assert channels.SEND in api_tokens.SCOPES and channels.REPLY in api_tokens.SCOPES
    db = Database(tmp_path / "iso.db")
    try:
        api_tokens.create_token(db, "generalist")
        agent = api_tokens.set_scopes(db, "generalist", ["all"], granted=True)
        assert channels.SEND not in agent.scopes and channels.REPLY not in agent.scopes
        assert not any(t.allows(agent) for t in channels.TOOLS)
        # Explicit grant works, and ungrant all still revokes opt-in scopes too.
        agent = api_tokens.set_scopes(db, "generalist", [channels.SEND], granted=True)
        assert channels.SEND in agent.scopes
        agent = api_tokens.set_scopes(db, "generalist", ["all"], granted=False)
        assert agent.scopes == frozenset()
        # Switching back to core config isolates SCOPES immediately without global leakage.
        plugins.load((), activate=True)
        assert channels.SEND not in api_tokens.SCOPES
        with pytest.raises(api_tokens.TokenError):
            api_tokens.set_scopes(db, "generalist", [channels.SEND], granted=True)
    finally:
        db.close()


async def test_owner_pause_holds_one_mailbox_and_keeps_others(mailbox, capsys):
    db, app, call, cfg = mailbox
    rows = [{"handle": "other", "profile": "other", "adapter": "codex", "senders": ["writer"]}]
    bots.apply(db, {"schema": 1, "bots": rows})
    api_tokens.set_scopes(db, "other", [channels.REPLY], granted=True)
    first = {"bot": "worker", "text": "before pause", "request_id": "p-1"}
    assert (await call("writer", "message_bot", **first)) == ("Queued message #1.", False)
    assert bots.main(["--database", str(cfg.db_path), "mailbox", "worker", "pause"]) == 0
    assert "@worker mailbox paused" in capsys.readouterr().out
    # Sends to the paused bot are refused (retry-safe); a retry of an already queued request still dedupes.
    text, err = await call("writer", "message_bot", bot="worker", text="during pause", request_id="p-2")
    assert err and "paused" in text and "request_id" in text
    assert (await call("writer", "message_bot", **first)) == ("Queued message #1.", False)
    # The paused bot can neither pull nor answer; its queue is kept.
    assert (await call("worker", "receive_channel"))[1]
    assert (await call("worker", "reply_on_channel", id=1, text="nope"))[1]
    # Other mailboxes are unaffected.
    assert (await call("writer", "message_bot", bot="other", text="hi", request_id="o-1")) == ("Queued message #1.", False)
    assert json.loads((await call("other", "receive_channel"))[0])[0]["id"] == 1
    assert bots.main(["--database", str(cfg.db_path), "mailbox", "worker", "status"]) == 0
    assert "paused" in capsys.readouterr().out
    assert bots.main(["--database", str(cfg.db_path), "mailbox", "worker", "resume"]) == 0
    assert "@worker mailbox open" in capsys.readouterr().out
    assert [m["id"] for m in json.loads((await call("worker", "receive_channel"))[0])] == [1]
    assert (await call("writer", "message_bot", bot="worker", text="during pause", request_id="p-2")) == ("Queued message #2.", False)


async def _queue_one(call):
    args = {"bot": "worker", "text": "fixture request", "request_id": "wait-1"}
    assert (await call("writer", "message_bot", **args)) == ("Queued message #1.", False)


async def test_wait_for_bot_reply_returns_once_the_final_reply_arrives(mailbox, monkeypatch):
    import asyncio

    from homebase import longpoll

    monkeypatch.setattr(longpoll, "POLL_S", 0.02)
    longpoll.reset()  # an earlier test's MCP app shutdown may have released all waits
    _, _, call, _ = mailbox
    await _queue_one(call)
    waiting = asyncio.create_task(call("writer", "wait_for_bot_reply", bot="worker", id=1, timeout_s=10))
    await asyncio.sleep(0.2)
    assert not waiting.done()
    assert not (await call("worker", "reply_on_channel", id=1, text="working on it", final=False))[1]
    await asyncio.sleep(0.2)
    assert not waiting.done()  # an interim reply doesn't end the wait
    assert not (await call("worker", "reply_on_channel", id=1, text="all done"))[1]
    text, err = await asyncio.wait_for(waiting, 5)
    assert not err and "all done" in text and "working on it" in text and not text.startswith("pending")
    again, err = await call("writer", "check_bot_reply", bot="worker", id=1)
    assert not err and again.startswith("done")  # cursor advanced: nothing new...
    # ...but if that wait's answer never reached the caller, asking by id still returns the final reply
    assert "Already read" in again and "all done" in again and "working on it" not in again
    assert (await call("writer", "read_bot_inbox", bot="worker"))[0] == "No unread replies."  # inbox stays unread-only


async def test_check_by_id_shows_nothing_again_until_the_message_is_done(mailbox):
    _, _, call, _ = mailbox
    await _queue_one(call)
    assert not (await call("worker", "reply_on_channel", id=1, text="working on it", final=False))[1]
    assert "working on it" in (await call("writer", "check_bot_reply", bot="worker", id=1))[0]
    text, _ = await call("writer", "check_bot_reply", bot="worker", id=1)
    assert "working on it" not in text and "Already read" not in text  # interim replies aren't repeated


async def test_wait_for_bot_reply_times_out_pending_with_only_interim_replies(mailbox, monkeypatch):
    from homebase import longpoll

    monkeypatch.setattr(longpoll, "POLL_S", 0.02)
    longpoll.reset()  # an earlier test's MCP app shutdown may have released all waits
    _, _, call, _ = mailbox
    await _queue_one(call)
    assert not (await call("worker", "reply_on_channel", id=1, text="working on it", final=False))[1]
    text, err = await call("writer", "wait_for_bot_reply", bot="worker", id=1, timeout_s=1)
    assert not err and text.startswith("pending")
    assert "working on it" in (await call("writer", "check_bot_reply", bot="worker", id=1))[0]  # still unread


async def test_wait_for_bot_reply_checks_its_arguments(mailbox):
    _, _, call, _ = mailbox
    await _queue_one(call)
    assert (await call("writer", "wait_for_bot_reply", bot="worker", id=7, timeout_s=1))[1]
    assert (await call("writer", "wait_for_bot_reply", bot="worker", id=1, timeout_s=0))[1]
    assert (await call("outside", "wait_for_bot_reply", bot="worker", id=1, timeout_s=1))[1]
