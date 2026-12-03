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
    # A plugin instance registers scopes for the app it initializes. Keep its
    # registration and active-app pointers out of other tests in this process.
    scopes = api_tokens.SCOPES.copy()
    monkeypatch.setattr(api_tokens, "SCOPES", scopes)
    monkeypatch.setattr(mcp_tools, "SCOPES", scopes)
    monkeypatch.setattr(plugins, "_LOADED", plugins._LOADED.copy())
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
