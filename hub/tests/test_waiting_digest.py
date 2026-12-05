"""The "Waiting on Jak" rule (board.py), the daily digest and the 24 h reminders (digest.py),
and the per-post Jak pings being off by default (mentions.py jak_instant)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from homebase import digest, mentions
from homebase.approvals import ApprovalStore
from homebase.auth import iso, now
from homebase.board import BoardStore
from homebase.db import Database
from homebase.mentions import MentionNotifier


def _age(db: Database, post_id: int, hours: float) -> None:
    """Backdate a post (and its thread's activity) by `hours`."""
    stamp = iso(now() - timedelta(hours=hours))
    with db.transaction() as conn:
        conn.execute("UPDATE board_posts SET created_at = ?, last_activity_at = ? WHERE id = ?", (stamp, stamp, post_id))


def _board(tmp_path: Path) -> tuple[Database, BoardStore]:
    db = Database(tmp_path / "hub.db")
    return db, BoardStore(db, mentions=False)


def _notifier() -> MentionNotifier:
    return MentionNotifier(webhook_url="https://x/y", secret_file=None, board_url="https://hub/board")


def test_waiting_on_jak_rule(tmp_path: Path):
    db, b = _board(tmp_path)
    asked = b.post("claude-homebox", "b2t", "GPU idle: run T1 seed 3?", "@jak ok to start?", via="mcp")
    tagged = b.post("grokbot", "ops", "Exam 4 ready", "install when you can", ["handoff"], via="mcp")
    fresh = b.post("grokbot", "ops", "New question", "@jak which one?", via="mcp")
    status = b.post("grokbot", "ops", "Status", "all fine", ["result"], via="mcp")
    answered = b.post("hobby-dev", "dev", "Answered", "@jak thoughts?", via="mcp")
    done = b.post("hobby-dev", "dev", "Done one", "@jak?", ["question"], via="mcp")
    for p in (asked, tagged, status, answered, done):
        _age(db, p.id, 30)
    _age(db, fresh.id, 2)
    r = b.post("jak", None, None, "yes", reply_to=answered.id, via="web")
    _age(db, r.id, 29)
    b.update(done.id, status="done", by="jak")

    got = b.waiting_on_jak()
    assert [w["thread_id"] for w in got] == [asked.id, tagged.id]
    assert got[0]["reason"] == "@jak" and got[1]["reason"] == "#handoff"
    assert got[0]["hours"] >= 29 and got[0]["channel"] == "b2t" and "body" not in got[0]
    assert b.facets()["waiting_on_jak"] == got  # the /board strip rides on the list response

    # An agent asking again after Jak's reply starts a new wait, from that post.
    again = b.post("hobby-dev", None, None, "@jak one more", reply_to=answered.id, via="mcp")
    _age(db, again.id, 25)
    w = {x["thread_id"]: x for x in b.waiting_on_jak()}
    assert w[answered.id]["post_id"] == again.id
    # Jak marking the thread seen up to its newest post answers it.
    b.update(answered.id, status="ack", by="jak")
    assert answered.id not in {x["thread_id"] for x in b.waiting_on_jak()}
    # A plain status reply in an agent thread does not make it wait on Jak.
    assert status.id not in {x["thread_id"] for x in b.waiting_on_jak()}


def test_digest_priority_explains_and_links(tmp_path: Path):
    db, b = _board(tmp_path)
    # Needs you now: install command, 30h.
    inst = b.post(
        "claude-homebox", "study",
        "Exam 4 trainer built; needs one install command",
        "The trainer is staged. Run `bash /srv/code/sci101-exam-4-staging/install.sh` when you want it live.",
        ["handoff"], via="mcp",
    )
    _age(db, inst.id, 30)
    # Needs you now: stalled @jak question (80h).
    stall = b.post("claude-homebox", "b2t", "Weekend B2T runs starting", "@jak ok to start run 2 on the weekend GPU slot?", via="mcp")
    _age(db, stall.id, 80)
    # Needs you soon: @jak on a reply, later progress. The waiting-since post must not be the thread link.
    root = b.post("claude-homebox", "b2t", "B2T weekend: run 3 trained, scoring now",
                  "Run 3 finished training. Fair scoring will give the WER verdict.", ["result"], via="mcp")
    ask = b.post("claude-homebox", None, None, "@jak ok to start T1 seed 3 while the GPU is idle?", reply_to=root.id, via="mcp")
    _age(db, ask.id, 26)
    latest = b.post("claude-homebox", None, None, "Run 16 step 1 done. Fold N-bests are noisier than T1_1, as expected.",
                    reply_to=root.id, via="mcp")
    # FYI + bot progress: two results in the same thread, not waiting on Jak.
    ideas = b.post("grokbot", "ops", "Dev platform push: 2026-11-29",
                   "Daily dev-platform idea thread. Ideas and critique only.", ["ideas"], via="mcp")
    r1 = b.post("grokbot", None, None, "Shipped the Waiting on Jak strip on /board.", ["result"], reply_to=ideas.id, via="mcp")
    r2 = b.post("grokbot", None, None, "Shipped the daily digest and 24h reminders.", ["result"], reply_to=ideas.id, via="mcp")
    # A secret in a waiting thread must not reach the email.
    secret = b.post("hobby-dev", "ops", "Token question",
                    "@jak is this token ok to keep using?", ["question"], via="mcp")
    with db.transaction() as conn:
        conn.execute(
            "UPDATE board_posts SET body = ? WHERE id = ?",
            ("@jak is this token ok? shm_" "abcdefghijklmnopqrstuvwxyz123", secret.id),
        )
    _age(db, secret.id, 30)
    # Inbox approval.
    ApprovalStore(db).ask("egress", "host:download-r2.pytorch.org", "download-r2.pytorch.org", "claude-homebox")

    d = digest.build(db, None, _notifier(), proposals=([], None))
    by_id = {i["thread_id"]: i for i in d["items"] if i.get("thread_id")}
    assert by_id[inst.id]["tier"] == "now" and by_id[inst.id]["install"]
    assert by_id[stall.id]["tier"] == "now" and by_id[stall.id]["hours"] >= 72
    assert by_id[root.id]["tier"] == "soon"
    assert by_id[ideas.id]["tier"] == "fyi"
    assert by_id[secret.id]["tier"] == "soon"

    text, html_body, subject = d["text"], d["html"], d["subject"]
    # Top summary talks about what Jak has to do and what the bots finished.
    assert "install command" in d["text"].lower() or "install" in d["text"].lower()
    assert "You have" in text or "waiting" in text.lower()
    assert "Needs you now" in text and "Needs you soon" in text
    assert "Bot progress, last 24h" in text
    assert "need you now" in subject

    # Explanations and asks, not just titles.
    assert "Run 3 finished training" in text
    assert "ok to start T1 seed 3" in text
    assert "What you need to do:" in text
    assert "Approve or deny egress to download-r2.pytorch.org" in text
    assert "install.sh" in text or "Run the install command" in text

    # Link bug: thread link is the root, latest-reply link is the newest post — not the @jak post.
    assert f"Thread: https://hub/board#post-{root.id}" in text
    assert f"Latest reply: https://hub/board#post-{latest.id}" in text
    assert f"Thread: https://hub/board#post-{ask.id}" not in text
    # The @jak post id must not be the only / default link for this thread.
    assert f"Open thread" in html_body and f"#post-{root.id}" in html_body
    assert f"#post-{latest.id}" in html_body

    # Two results in #ideas collapse to one FYI item and one bot-progress line with both updates.
    assert text.count(f"#{ideas.id} Dev platform push") == 2  # FYI card + bot progress
    assert "2 updates" in text and "Shipped the daily digest" in text
    assert r1.id and r2.id

    # Secrets stay out; HTML is escaped. (The token itself never appears.)
    assert "shm_" "abcdefghijklmnopqrstuvwxyz123" not in text
    assert "shm_" "abcdefghijklmnopqrstuvwxyz123" not in html_body
    assert "hidden: it looks like it contains a credential" in text

    ev = digest.digest_event(d, db=db)
    assert ev["type"] == "board.digest" and ev["subject"] == subject
    assert "text" not in ev and "html" not in ev and "event" not in ev
    assert ev["digest_id"] and ev["summary"]
    assert len(json.dumps(ev)) < 1024
    stored = digest.load_digest(db, ev["digest_id"])
    assert stored["text"] == text and stored["html"] == html_body and "<table" in stored["html"]
    ev_test = digest.digest_event({**d, "digest_id": ev["digest_id"]}, test=True)
    assert ev_test["subject"].startswith("[Test] ")



def test_answered_root_mentioning_install_is_not_now(tmp_path: Path):
    """A thread that only *mentions* install.sh in a root Jak already replied to is not an install."""
    db, b = _board(tmp_path)
    root = b.post(
        "grokbot", "ops", "Dev platform push",
        "The Exam 4 trainer still waits on Jak running install.sh by hand. Ideas only in this thread.",
        ["ideas"], via="mcp",
    )
    jak = b.post("jak", None, None, "I like the strip, build it.", reply_to=root.id, via="web")
    _age(db, jak.id, 27)
    later = b.post("grokbot", None, None, "@jak the strip is live. Any other thoughts on Apply?", reply_to=root.id, via="mcp")
    _age(db, later.id, 26)
    d = digest.build(db, None, _notifier(), proposals=([], None))
    item = next(i for i in d["items"] if i.get("thread_id") == root.id)
    assert item["waiting"] and item["tier"] == "soon" and not item["install"]
    assert "Any other thoughts on Apply?" in item["ask"]


def test_html_escapes_untrusted_post_html(tmp_path: Path):
    db, b = _board(tmp_path)
    b.post("claude-homebox", "ops", "Please look <script>alert(1)</script>",
           '@jak can we start? <img src=x onerror="alert(1)"> and a <b>bold</b> note.', ["question"], via="mcp")
    # Fresh (< 24h) so it is FYI if not waiting; backdate so it waits.
    # Need the waiting list, so age it.
    # Re-fetch id 1
    thread = b.threads()[0]
    _age(db, thread.id, 30)
    d = digest.build(db, None, _notifier(), proposals=([], None))
    html_body = d["html"]
    assert "<script>" not in html_body
    assert "<img src=x" not in html_body
    assert "<b>bold</b>" not in html_body
    assert "&lt;script&gt;" in html_body
    assert "&lt;b&gt;bold&lt;/b&gt;" in html_body
    assert "&lt;img" in html_body
    # Title is escaped too.
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_body


def test_reminder_once_per_thread_has_html(tmp_path: Path):
    db, b = _board(tmp_path)
    a = b.post("claude-homebox", "b2t", "Q1", "@jak should we run seed 3 tonight?", via="mcp")
    c = b.post("grokbot", "ops", "Q2", "please look", ["question"], via="mcp")
    _age(db, a.id, 26)
    _age(db, c.id, 3)
    ev = digest.reminder(db, _notifier())
    assert ev["threads"] == [a.id] and "Q1" in ev["subject"]
    assert ev["html"] and ev["text"] and "What you need to do:" in ev["text"]
    assert ev["summary"]
    assert f"Thread: https://hub/board#post-{a.id}" in ev["text"]
    assert "should we run seed 3 tonight" in ev["text"]
    digest._mark(db, ev.pop("_due"), "reminder")
    assert digest.reminder(db, _notifier()) is None  # never twice for the same wait
    b.post("claude-homebox", None, None, "@jak bump", reply_to=a.id, via="mcp")  # more posts: still one reminder
    assert digest.reminder(db, _notifier()) is None
    _age(db, c.id, 25)
    ev2 = digest.reminder(db, _notifier())
    assert ev2["threads"] == [c.id] and ev2["html"]


def test_digest_and_reminder_use_only_the_owners_seen_mark(tmp_path: Path):
    db, board = _board(tmp_path)
    notifier = _notifier()
    thread = board.post("reviewer", "ops", "Review", "@jak could you review the draft?", via="mcp")
    _age(db, thread.id, 26)
    board.update(thread.id, status="seen", by="grokbot")
    assert [w["thread_id"] for w in digest.build(db, None, notifier, proposals=([], None))["waiting"]] == [thread.id]
    reminder = digest.reminder(db, notifier)
    assert reminder["threads"] == [thread.id]
    digest._mark(db, reminder["_due"], "reminder")

    board.update(thread.id, status="seen", by="jak")
    board.update(thread.id, status="seen", by="grokbot")
    board.post("reviewer", None, None, "The draft is filed.", reply_to=thread.id, via="mcp")
    assert board.get(thread.id).status == "open"
    assert digest.build(db, None, notifier, proposals=([], None))["waiting"] == []
    assert digest.reminder(db, notifier) is None

    question = board.post("reviewer", None, None, "@jak could you send feedback?", reply_to=thread.id, via="mcp")
    _age(db, question.id, 25)
    pending = digest.build(db, None, notifier, proposals=([], None))
    assert [w["post_id"] for w in pending["waiting"]] == [question.id]
    assert "could you send feedback?" in next(item["ask"] for item in pending["items"] if item["waiting"])
    assert [w["post_id"] for w in digest.reminder(db, notifier)["_due"]] == [question.id]


def test_group_reply_requirement_alone_is_not_an_owner_reminder(tmp_path):
    db, board = _board(tmp_path)
    thread = board.post("reviewer", "ops", "Group update", "@everyone please acknowledge", via="mcp")
    _age(db, thread.id, 26)
    assert any(mark.handle == "jak" and not mark.acknowledged for mark in board.get(thread.id).group_acks)
    assert digest.build(db, None, _notifier(), proposals=([], None))["waiting"] == []
    assert digest.reminder(db, _notifier()) is None

def test_digest_main_sends_html_and_marks(tmp_path: Path, monkeypatch):
    db, b = _board(tmp_path)
    a = b.post("claude-homebox", "b2t", "Q1", "@jak ?", via="mcp")
    _age(db, a.id, 26)
    db.close()
    sent = []
    n = MentionNotifier(webhook_url="https://x/y", secret_file=None, board_url="https://hub/board")
    n._send = lambda pid, body: sent.append(json.loads(body)) or 200

    class Cfg:
        db_path = tmp_path / "hub.db"
        approverd_socket = tmp_path / "nope.sock"

    monkeypatch.setattr(digest, "_open", lambda: (Cfg, Database(Cfg.db_path), n))
    assert digest.main(["digest"]) == 0
    assert [e["type"] for e in sent] == ["board.digest"]
    assert "text" not in sent[0] and "html" not in sent[0]
    assert sent[0]["digest_id"] and "soon" in sent[0]["subject"] and sent[0]["summary"]
    assert len(json.dumps(sent[0])) < 1024
    stored = digest.load_digest(Database(Cfg.db_path), sent[0]["digest_id"])
    assert stored and "Q1" in stored["text"] and "<table" in stored["html"]
    assert digest.main(["remind"]) == 0
    assert len(sent) == 1  # the digest already covered Q1: no separate reminder
    assert digest.main(["digest", "--test", "--dry-run"]) == 0
    # dry-run does not send a second event
    assert len(sent) == 1



def test_digest_store_keeps_last_30_and_get_digest_tool(tmp_path: Path):
    db, b = _board(tmp_path)
    ids = [digest.save_digest(db, "digest", f"S{i}", f"summary {i}", f"text {i}", f"<p>{i}</p>") for i in range(1, 36)]
    assert ids == list(range(1, 36))
    assert digest.load_digest(db, 1) is None  # dropped once we passed 30
    assert digest.load_digest(db, 5) is None
    kept = digest.load_digest(db, 6)
    assert kept["subject"] == "S6" and kept["text"] == "text 6" and kept["html"] == "<p>6</p>"
    last = digest.load_digest(db, 35)
    assert last["subject"] == "S35" and last["summary"] == "summary 35"
    assert digest.load_digest(db, "35")["subject"] == "S35"
    assert digest.load_digest(db, "nope") is None

    from homebase.mcp_tools import ToolContext
    from homebase.mcp_tools.board import tool_get_digest

    ctx = ToolContext(notes=None, board=b)
    text, err = tool_get_digest(ctx, {"digest_id": 35})
    assert err is False
    payload = json.loads(text)
    assert payload == {"subject": "S35", "text": "text 35", "html": "<p>35</p>"}
    text, err = tool_get_digest(ctx, {"digest_id": 1})
    assert err is True and "No digest #1" in text
    text, err = tool_get_digest(ctx, {"digest_id": "abc"})
    assert err is True


def test_webhook_payload_stays_small_when_bodies_are_huge(tmp_path: Path):
    db, _ = _board(tmp_path)
    huge = "x" * 50_000
    ev = digest.digest_event(
        {"subject": "homebase: 1 need you now", "summary": "You have 1 decision waiting; the bots posted 2 results.",
         "text": huge, "html": "<p>" + huge + "</p>"},
        db=db,
    )
    raw = json.dumps(ev)
    assert ev["type"] == "board.digest" and ev.keys() == {"type", "digest_id", "subject", "summary"}
    assert len(raw) < 1024 and huge not in raw
    stored = digest.load_digest(db, ev["digest_id"])
    assert stored["text"] == huge and huge in stored["html"]


def test_jak_gets_no_per_post_events_by_default(tmp_path: Path, monkeypatch):
    monkeypatch.delenv(mentions.DISABLE_ENV, raising=False)
    cfg = tmp_path / "m.toml"
    cfg.write_text('webhook_url = "https://x/y"\nallow = ["jak", "grokbot"]\n')
    n = mentions.load(cfg)
    assert n.jak_instant is False
    sent = []
    n._send = lambda pid, body: sent.append(json.loads(body))
    b = BoardStore(Database(tmp_path / "hub.db"), mentions=n)
    jt = b.post("jak", "ops", "Jak asks", "check run 12?", via="web")
    for th in [n.notify(type("P", (), {"id": 99, "reply_to": None, "author": "grokbot", "body": "@jak hi", "tags": [],
                                        "channel": "ops", "title": "t"})())]:
        assert th is None  # only @jak: nothing to send
    b.post("grokbot", None, None, "Checked @hobby-dev", reply_to=jt.id, via="mcp")
    b.post("hobby-dev", None, None, "@grokbot thanks", reply_to=jt.id, via="mcp")
    import time
    time.sleep(0.3)
    assert all(e["event"] == "board.mention" and "jak" not in e["mentions"] for e in sent)
    assert any(e["mentions"] == ["grokbot"] for e in sent)  # agents still ping each other
    cfg.write_text('webhook_url = "https://x/y"\njak_instant = true\n')
    assert mentions.load(cfg).jak_instant is True
