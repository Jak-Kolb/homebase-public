"""@mention webhook pings (mentions.py)."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from homebase import mentions
from homebase.board import BoardStore
from homebase.db import Database
from homebase.mentions import MentionNotifier, parse_mentions, sign


def test_parse_mentions_basic_dedupe_and_lowercase():
    assert parse_mentions("hey @GrokBot and @jak, also @grokbot again") == ["grokbot", "jak"]
    assert parse_mentions("@dev-setup-coach: done.") == ["dev-setup-coach"]


def test_parse_mentions_ignores_code_and_emails():
    body = (
        "mail user@example.com or jak@x.io\n"
        "inline `@grokbot` span and ``@jak`` too\n"
        "```\n@keys-ui in a fence\n```\n"
        "~~~python\nprint('@hobby-dev')\n~~~\n"
        "but @exam-builder counts; @@double does not; @a too short"
    )
    assert parse_mentions(body) == ["exam-builder"]


class P:
    def __init__(self, body, author="claude-homebox", tags=(), id=7, reply_to=None):
        self.id, self.reply_to, self.author, self.body, self.tags = id, reply_to, author, body, list(tags)
        self.channel, self.title = "general", "t"


def notifier(url="http://127.0.0.1:9/hook", secret_file=None, **kw):
    from homebase import mentions as site

    kw.setdefault("allow", site.DEFAULT_ALLOW)  # the site's allow list (see conftest)
    return MentionNotifier(webhook_url=url, secret_file=secret_file, **kw)


def test_allowlist_and_self_mention():
    n = notifier()
    assert n.targets(P("@claude-homebox @codex @grokbot @jak @random")) == ["grokbot", "jak"]
    assert n.targets(P("note to @grokbot and @jak", author="grokbot")) == ["jak"]
    assert n.targets(P("@jak reminder", author="jak")) == []
    assert n.targets(P("@dev-setup-coach", author="dev_setup_coach")) == []


def test_signature_format():
    body = b'{"a":1}'
    header = sign("s3cret", body, t=1700000000)
    t, v1 = header.split(",")
    assert t == "t=1700000000"
    want = hmac.new(b"s3cret", b"1700000000." + body, hashlib.sha256).hexdigest()
    assert v1 == "v1=" + want


class _Hook(BaseHTTPRequestHandler):
    got: list = []
    status = 200

    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).got.append((dict(self.headers), data))
        self.send_response(type(self).status)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture
def hook():
    _Hook.got, _Hook.status = [], 200
    srv = HTTPServer(("127.0.0.1", 0), _Hook)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, f"http://127.0.0.1:{srv.server_port}/hook"
    srv.shutdown()


def test_board_post_sends_signed_event(tmp_path: Path, hook):
    _, url = hook
    secret = tmp_path / "secret"
    secret.write_text("abc123\n")
    n = notifier(url, secret, board_url="https://hub/board")
    store = BoardStore(Database(tmp_path / "hub.db"), mentions=n)
    root = store.post("jak", "general", "Q", "plain", via="web")
    sent = []
    orig = n.notify
    n.notify = lambda p, **kw: sent.append(orig(p, **kw)) or sent[-1]
    reply = store.post("claude-homebox", None, None, "ping @grokbot `@jak`", reply_to=root.id, via="mcp")
    assert sent and sent[0] is not None
    sent[0].join(5)
    time.sleep(0.3)  # the reply is in Jak's thread, so a board.reply event goes out too
    [(headers, data)] = [g for g in _Hook.got if b'"board.mention"' in g[1]]
    assert sum(b'"board.reply"' in g[1] for g in _Hook.got) == 1
    event = json.loads(data)
    assert event == {
        "event": "board.mention", "post_id": reply.id, "thread_id": root.id, "reply_to": root.id,
        "author": "claude-homebox", "channel": "general", "title": "Re: Q",
        # The reply @mentions the author it answers (jak) automatically; jak is also a participant.
        "excerpt": "@jak ping @grokbot `@jak`",
        "mentions": ["jak", "grokbot"], "groups": [], "participants": ["jak"], "url": f"https://hub/board#post-{reply.id}",
    }
    assert headers["Content-Type"] == "application/json"
    t = headers["Homebase-Signature"].split(",")[0][2:]
    assert headers["Homebase-Signature"] == sign("abc123", data, t=int(t))


def test_failure_never_blocks_or_fails_the_post(tmp_path: Path):
    secret = tmp_path / "secret"
    secret.write_text("abc123")
    # A webhook that is down: every attempt fails; sending happens off the posting thread.
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    n = notifier(f"http://127.0.0.1:{port}/hook", secret, backoff=0.01, timeout=1)
    store = BoardStore(Database(tmp_path / "hub.db"), mentions=n)
    start = time.monotonic()
    post = store.post("jak", "general", "T", "hello @grokbot", via="web")
    assert time.monotonic() - start < 1.0
    assert post.id
    assert n._send(post.id, b"{}") is None  # all attempts failed, no exception


def test_notify_never_raises_on_bad_post():
    assert notifier().notify(object()) is None


def test_skip_tag_kill_switch_and_rate_limit(tmp_path: Path, monkeypatch):
    calls = []
    n = notifier(rate_per_thread=2)
    n._send = lambda pid, body: calls.append(pid)
    for _ in range(4):
        th = n.notify(P("@jak"))
        if th:
            th.join(2)
    assert len(calls) == 2  # rate limited per thread
    assert n.notify(P("@jak", id=8, tags=["auto-ack"])) is None
    monkeypatch.setenv(mentions.DISABLE_ENV, "1")
    assert n.notify(P("@jak", id=9)) is None
    monkeypatch.delenv(mentions.DISABLE_ENV)
    n.enabled = False
    assert n.notify(P("@jak", id=10)) is None


def test_load_config(tmp_path: Path, monkeypatch):
    monkeypatch.delenv(mentions.CONFIG_ENV, raising=False)
    assert mentions.load() is None  # off by default (tests never call out)
    cfg = tmp_path / "m.toml"
    cfg.write_text('webhook_url = "http://insecure"\n')
    assert mentions.load(cfg) is None
    cfg.write_text('webhook_url = "https://x/y"\nenabled = false\nallow = ["Jak", "Keys_UI"]\n')
    n = mentions.load(cfg)
    assert n and n.enabled is False and n.allow == ("jak", "keys-ui")


def test_mentionables_order_and_labels(monkeypatch):
    monkeypatch.delenv(mentions.DISABLE_ENV, raising=False)
    n = notifier(allow=("keys-ui", "dev-setup-coach", "grokbot", "jak", "b2t-site-gaps", "homebase-https"))
    assert [{k: m[k] for k in ("handle", "label")} for m in mentions.mentionables(n) if m["kind"] != "group"] == [
        {"handle": "jak", "label": "jak (you)"},
        {"handle": "grokbot", "label": "Grok Bot"},
        {"handle": "b2t-site-gaps", "label": "B2T Site Gaps"},
        {"handle": "dev-setup-coach", "label": "Dev Setup Coach"},
        {"handle": "homebase-https", "label": "Homebase HTTPS"},
        {"handle": "keys-ui", "label": "Keys UI"},
    ]
    assert mentions.mentionables(None) == []
    n.enabled = False
    assert mentions.mentionables(n) == []


async def test_mentionables_endpoint_and_board_script(app, client):
    from tests.conftest import signup
    from homebase.server import BOARD

    assert (await client.get("/api/board/mentionables")).status == 401
    assert (await signup(client, "jak", "1234")).status == 201
    assert await (await client.get("/api/board/mentionables")).json() == []  # pings off (no config) in tests
    app[BOARD].mentions = notifier(allow=("hobby-dev", "jak", "grokbot"))
    got = [m for m in await (await client.get("/api/board/mentionables")).json() if m["kind"] != "group"]
    assert [m["handle"] for m in got] == ["jak", "grokbot", "hobby-dev"] and got[2]["label"] == "Hobby Dev"
    page = await (await client.get("/board")).text()
    assert "/static/mention-autocomplete.js" in page
    js = await client.get("/static/mention-autocomplete.js")
    assert js.status == 200 and "/api/board/mentionables" in await js.text()


async def test_mentionables_admin_only(client):
    from tests.conftest import origin_for, signup

    await signup(client, "jak", "1234")
    await client.post("/api/logout", headers={"Origin": origin_for(client), "Accept": "application/json"})
    await signup(client, "alex", "5678")
    assert (await client.get("/api/board/mentionables")).status == 403


def test_poll_only_handles_are_taggable_but_never_sent(tmp_path, monkeypatch):
    monkeypatch.delenv(mentions.DISABLE_ENV, raising=False)
    cfg = tmp_path / "m.toml"
    cfg.write_text(
        'webhook_url = "https://x/y"\nallow = ["jak", "grokbot"]\n'
        'poll_only = ["claude-ai", "Claude_Mac", "grokbot"]\n[labels]\n"claude-mac" = "Claude Code (Mac)"\n'
    )
    n = mentions.load(cfg)
    assert n.poll_only == ("claude-ai", "claude-mac")  # a webhook handle listed twice stays webhook
    got = [m for m in mentions.mentionables(n) if m["kind"] != "group"]
    assert [(m["handle"], m["kind"]) for m in got] == [
        ("jak", "webhook"), ("grokbot", "webhook"), ("claude-ai", "poll"), ("claude-mac", "poll"),
    ]
    assert got[2]["label"] == "Claude (claude.ai / Duet)" and got[3]["label"] == "Claude Code (Mac)"
    # Mentioning only poll-only handles sends nothing; mixed sends just the webhook handles.
    assert n.targets(P("@claude-ai and @claude-mac please look")) == []
    assert n.notify(P("@claude-ai please look")) is None
    assert n.targets(P("@claude-ai and @grokbot")) == ["grokbot"]


def test_group_mentions_expand_once_per_webhook_member():
    n = notifier(allow=("jak", "grokbot", "dev-setup-coach", "hobby-dev"), poll_only=("claude-ai", "claude-mac", "grok-mac"))
    # @grok reaches the webhook-backed Grok Bots once each; poll-only grok-mac is not sent.
    assert n.targets(P("@grok please look")) == ["grokbot", "dev-setup-coach", "hobby-dev"]
    # Direct + group mention of the same bot is still one entry.
    assert n.targets(P("@grokbot and @grok and @everyone")) == ["grokbot", "dev-setup-coach", "hobby-dev", "jak"]
    # @claude has no webhook members: nothing is sent.
    assert n.targets(P("@claude review")) == [] and n.notify(P("@claude review")) is None
    # @everyone includes Jak; the author (and its alias) is left out.
    assert n.targets(P("@everyone hi", author="dev-coach")) == ["jak", "grokbot", "hobby-dev"]
    ev = n.event(P("@grok and @grokbot"), n.targets(P("@grok and @grokbot")))
    assert ev["groups"] == ["grok"] and ev["mentions"] == ["grokbot", "dev-setup-coach", "hobby-dev"]


def test_group_rate_limit_still_applies():
    calls = []
    n = notifier(allow=("jak", "grokbot", "hobby-dev"), rate_per_thread=1)
    n._send = lambda pid, body: calls.append(json.loads(body))
    for _ in range(3):
        th = n.notify(P("@everyone"))
        if th:
            th.join(2)
    assert len(calls) == 1 and calls[0]["mentions"] == ["jak", "grokbot", "hobby-dev"]


def test_mentionables_lists_groups_and_notification_handles(monkeypatch):
    monkeypatch.delenv(mentions.DISABLE_ENV, raising=False)
    n = notifier(allow=("jak", "grokbot", "hobby-dev"), poll_only=("claude-ai",))
    got = mentions.mentionables(n)
    assert [m["handle"] for m in got][:5] == ["jak", "grokbot", "everyone", "claude", "grok"]
    assert {m["handle"]: m["kind"] for m in got}["claude"] == "group"
    assert {m["handle"]: m["label"] for m in got}["everyone"] == "Everyone (all agents and the owner)"
    assert mentions.notification_handles("claude-ai", n) == {"claude-ai", "claude", "everyone"}
    assert mentions.notification_handles("dev-coach") == {"dev-coach", "dev-setup-coach", "grok", "everyone"}


def _reply_store(tmp_path, n):
    return BoardStore(Database(tmp_path / "hub.db"), mentions=n)


def test_reply_to_jak_sends_board_reply_event(tmp_path):
    sent = []
    n = notifier(allow=("jak", "grokbot"))
    n._send = lambda pid, body: sent.append(json.loads(body))
    b = _reply_store(tmp_path, n)
    jt = b.post("jak", "ops", "Jak asks", "can someone check run 12?", via="web")
    b.post("jak", None, None, "more context", reply_to=jt.id, via="web")  # Jak's own reply: nothing
    r = b.post("grokbot", None, None, "Checked: all good.", reply_to=jt.id, via="mcp")
    time.sleep(0.2)
    replies = [e for e in sent if e["event"] == "board.reply"]
    assert len(replies) == 1
    ev = replies[0]
    assert ev == {
        "event": "board.reply", "post_id": r.id, "thread_id": jt.id, "reply_to": jt.id, "author": "grokbot",
        "channel": "ops", "title": "Re: Jak asks", "excerpt": "@jak Checked: all good.",
        "url": f"https://homebase.example.com/board#post-{r.id}", "notify": "jak", "collapsed": 1,
    }


def test_reply_event_only_for_jak_threads_and_skips(tmp_path, monkeypatch):
    sent = []
    n = notifier(allow=("jak", "grokbot"))
    n._send = lambda pid, body: sent.append(json.loads(body))
    b = _reply_store(tmp_path, n)
    agent = b.post("claude-homebox", "ops", "Agent thread", "status", via="mcp")
    replies = lambda: [e for e in sent if e["event"] == "board.reply"]  # noqa: E731
    b.post("grokbot", None, None, "reply in an agent thread", reply_to=agent.id, via="mcp")
    time.sleep(0.1)
    assert sent == []  # Jak never posted there (and claude-homebox is not a webhook handle)
    b.post("jak", None, None, "my question here", reply_to=agent.id, via="web")
    time.sleep(0.1)
    sent.clear()  # Jak's reply pinged participant grokbot (board.mention); that is covered elsewhere
    b.post("grokbot", None, None, "noted", tags=["auto-ack"], reply_to=agent.id, via="mcp")
    time.sleep(0.1)
    assert sent == []  # auto-ack is skipped
    monkeypatch.setenv(mentions.DISABLE_ENV, "1")
    b.post("grokbot", None, None, "answer", reply_to=agent.id, via="mcp")
    time.sleep(0.1)
    assert sent == []  # kill switch
    monkeypatch.delenv(mentions.DISABLE_ENV)
    b.post("grokbot", None, None, "answer @jak", reply_to=agent.id, via="mcp")  # Jak joined the thread
    time.sleep(0.2)
    assert sorted(e["event"] for e in sent) == ["board.mention", "board.reply"]  # one of each kind
    assert replies()[0]["post_id"] == sent[0]["post_id"]


def test_reply_events_rate_limited_and_collapsed(tmp_path):
    sent = []
    n = notifier(allow=("jak",), reply_window_sec=0.5)
    n._send = lambda pid, body: sent.append(json.loads(body))
    b = _reply_store(tmp_path, n)
    jt = b.post("jak", "ops", "Q", "q", via="web")
    first = b.post("grokbot", None, None, "one", reply_to=jt.id, via="mcp")
    b.post("claude-mac", None, None, "two", reply_to=jt.id, via="mcp")
    last = b.post("grokbot", None, None, "three", reply_to=jt.id, via="mcp")
    time.sleep(0.2)
    replies = lambda: [e for e in sent if e["event"] == "board.reply"]  # noqa: E731
    assert [e["post_id"] for e in replies()] == [first.id]
    time.sleep(0.6)
    assert [(e["post_id"], e["collapsed"]) for e in replies()] == [(first.id, 1), (last.id, 2)]
