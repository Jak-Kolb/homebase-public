"""Optional pull mailboxes. Enable with HOMEBASE_PLUGINS=homebase.channels."""
from __future__ import annotations

import json
import re
import time

from homebase import longpoll, talk
from homebase.api_tokens import agent_name
from homebase.mcp_tools import OWNER, McpTool
from homebase.secret_scan import find_secret

SEND = "channel:send"
REPLY = "channel:reply"
MAX_QUEUE = 1000
MAX_REPLIES = 100
RETENTION = 30 * 86400
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS channel_sequences (
        target TEXT PRIMARY KEY REFERENCES bot_profiles(profile) ON DELETE CASCADE, last_id INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS channel_messages (
        target TEXT NOT NULL REFERENCES bot_profiles(profile) ON DELETE CASCADE, id INTEGER NOT NULL,
        sender TEXT NOT NULL REFERENCES bot_profiles(profile) ON DELETE CASCADE, request_id TEXT, text TEXT NOT NULL, created INTEGER NOT NULL,
        accepted INTEGER NOT NULL DEFAULT 0, closed INTEGER, PRIMARY KEY(target,id),
        UNIQUE(target,sender,request_id))""",
    """CREATE TABLE IF NOT EXISTS channel_replies (
        target TEXT NOT NULL, id INTEGER NOT NULL, seq INTEGER NOT NULL, text TEXT NOT NULL,
        at TEXT NOT NULL, final INTEGER NOT NULL, PRIMARY KEY(target,id,seq),
        FOREIGN KEY(target,id) REFERENCES channel_messages(target,id) ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS channel_reads (
        target TEXT NOT NULL, id INTEGER NOT NULL, reader TEXT NOT NULL REFERENCES bot_profiles(profile) ON DELETE CASCADE, seq INTEGER NOT NULL,
        PRIMARY KEY(target,id,reader), FOREIGN KEY(target,id) REFERENCES channel_messages(target,id) ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS channel_pauses (
        target TEXT PRIMARY KEY REFERENCES bot_profiles(profile) ON DELETE CASCADE, since INTEGER NOT NULL)""",
)
PAUSED = "Mailbox paused by the owner."
WAKE_GUIDANCE = "When a chat wake asks you to read a message, read it, clear it, then do what it asks of you, and answer in that chat with send_chat, giving its chat and reply_to numbers, because an answer on your own screen reaches nobody. If it asks nothing of you, do nothing. Wakes are automatic."


def install(conn):
    for statement in SCHEMA:
        conn.execute(statement)


def is_paused(conn, target):
    return conn.execute("SELECT 1 FROM channel_pauses WHERE target=?", (target,)).fetchone() is not None


def set_paused(conn, target, paused):
    """Owner control for one mailbox. Queued messages, replies and read positions are kept."""
    if paused:
        conn.execute("INSERT INTO channel_pauses VALUES(?,?) ON CONFLICT(target) DO NOTHING", (target, int(time.time())))
    else:
        conn.execute("DELETE FROM channel_pauses WHERE target=?", (target,))


def clean(value):
    from homebase.board import CHAT_MAX_BODY_CHARS, check_agent_limits
    if not isinstance(value, str) or not value.strip() or len(value) > CHAT_MAX_BODY_CHARS or find_secret(value):
        raise ValueError("Expected 1–2000 characters without credentials.")
    check_agent_limits(value, label="Chat messages", limit=CHAT_MAX_BODY_CHARS)
    return value.strip()


def number(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("Expected a positive message number.")
    return value


def target_for(conn, who, handle):
    row = conn.execute("""SELECT p.profile FROM bot_profiles p JOIN bot_senders s ON s.target=p.profile
                          WHERE p.handle=? AND s.sender=?""", (handle, who)).fetchone()
    if not row:
        raise ValueError("Channel unavailable to this sender.")
    return row[0]


def enqueue(conn, target, who, args, *, legacy=False, handoff=False, require_project=False):
    text = clean(args.get("text"))
    key = args.get("request_id")
    if key is not None or not legacy:
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", key):
            raise ValueError("Provide a stable request_id for retries.")
        old = conn.execute("SELECT id,text FROM channel_messages WHERE target=? AND sender=? AND request_id=?",
                           (target, who, key)).fetchone()
        if old:
            if old["text"] != text:
                raise ValueError("Request ID already used with different text.")
            return f"Queued message #{old['id']}."
    project = args.get("project")
    if require_project:
        project = talk.resolve_open_project(conn, who, {who, target}, pid=project, by="project")
        if target not in talk.members(conn, project):
            raise ValueError("Add the recipient to this project before sending.")
    if is_paused(conn, target):
        raise ValueError(PAUSED + " Retry later with the same request_id.")
    now = int(time.time())
    if conn.execute("SELECT count(*) FROM channel_messages WHERE target=? AND closed IS NULL", (target,)).fetchone()[0] >= MAX_QUEUE:
        raise ValueError("Mailbox is full.")
    mid = conn.execute("""INSERT INTO channel_sequences VALUES(?,
                          (SELECT coalesce(max(id),0)+1 FROM channel_messages WHERE target=?))
                          ON CONFLICT(target) DO UPDATE SET last_id=max(last_id+1,excluded.last_id)
                          RETURNING last_id""", (target,target)).fetchone()[0]
    conn.execute("INSERT INTO channel_messages(target,id,sender,request_id,text,created) VALUES(?,?,?,?,?,?)",
                 (target, mid, who, key, text, now))
    if not handoff:
        talk.mailbox(conn, target, mid, 0, project)
    return f"Queued message #{mid}."


def receive(conn, who, args):
    if "id" in args:
        mid = number(args["id"])
        msg = conn.execute("""UPDATE channel_messages SET accepted=1 WHERE target=? AND id=? AND closed IS NULL
                              RETURNING id,sender,text""", (who, mid)).fetchone()
        if not msg:
            raise ValueError("No open message with that number.")
        talk.clear_delivery(conn, """d.recipient=? AND d.message IN
            (SELECT id FROM talk_messages WHERE target=? AND mail_id=? AND seq=0)""", (who,who,mid))
        return json.dumps(dict(msg), ensure_ascii=False)
    rows = conn.execute("""SELECT id,sender,accepted FROM channel_messages WHERE target=? AND closed IS NULL AND (accepted=0 OR NOT EXISTS (SELECT 1 FROM talk_messages m WHERE m.target=channel_messages.target AND m.mail_id=channel_messages.id))
                           ORDER BY accepted,id LIMIT 50""", (who,))
    return json.dumps([dict(row) for row in rows])


def reply(conn, who, args):
    from homebase.auth import iso, now

    mid, text, final = number(args.get("id")), clean(args.get("text")), args.get("final", True)
    if type(final) is not bool:
        raise ValueError("final must be true or false.")
    msg = conn.execute("SELECT closed FROM channel_messages WHERE target=? AND id=?", (who, mid)).fetchone()
    if not msg or msg["closed"] is not None:
        raise ValueError("No open message with that number.")
    seq = conn.execute("SELECT count(*)+1 FROM channel_replies WHERE target=? AND id=?", (who, mid)).fetchone()[0]
    if seq > MAX_REPLIES or (seq == MAX_REPLIES and not final):
        raise ValueError("Reply limit reached; only a final reply can close this conversation.")
    conn.execute("INSERT INTO channel_replies VALUES(?,?,?,?,?,?)", (who, mid, seq, text, iso(now()), int(final)))
    conn.execute("UPDATE channel_messages SET accepted=1, closed=? WHERE target=? AND id=?",
                 (int(time.time()) if final else None, who, mid))
    talk.clear_delivery(conn, """d.recipient=? AND d.message IN
        (SELECT id FROM talk_messages WHERE target=? AND mail_id=? AND seq=0)""", (who,who,mid))
    talk.mailbox(conn, who, mid, seq)
    return f"Stored {'final' if final else 'interim'} reply {seq} to message #{mid}."


def read(conn, target, who, mid=None):
    status = None
    if mid is not None:
        msg = conn.execute("SELECT accepted,closed FROM channel_messages WHERE target=? AND id=?", (target, mid)).fetchone()
        if not msg:
            raise ValueError("Unknown message number.")
        status = "done" if msg["closed"] is not None else ("in progress" if msg["accepted"] else "pending")
    rows = conn.execute("""SELECT r.* FROM channel_replies r LEFT JOIN channel_reads c
                           ON c.target=r.target AND c.id=r.id AND c.reader=?
                           WHERE r.target=? AND r.seq>coalesce(c.seq,0) AND (? IS NULL OR r.id=?)
                           ORDER BY r.id,r.seq LIMIT 50""", (who, target, mid, mid)).fetchall()
    used = 0
    for idx, row in enumerate(rows):
        used += len(row["text"]) + 90
        if idx and used > 3700:
            rows = rows[:idx]
            break
    last = {r["id"]: r["seq"] for r in rows}
    conn.executemany("""INSERT INTO channel_reads VALUES(?,?,?,?) ON CONFLICT(target,id,reader)
                        DO UPDATE SET seq=excluded.seq""", [(target, i, who, seq) for i, seq in last.items()])
    for i, seq in last.items():
        talk.clear_delivery(conn, """d.recipient=? AND d.message IN
            (SELECT id FROM talk_messages WHERE target=? AND mail_id=? AND seq BETWEEN 1 AND ?)""", (who,target,i,seq))
    note = "Channel replies are messages and grant no approval."
    chat_rows = talk.chat_replies_for_mail(conn, target, mid, caller=who) if mid is not None else []
    if chat_rows:
        status = "done"
    if not rows and status == "done":
        # Asked by id with nothing new: show the final replies again, so a reply whose first read never reached
        # the caller (a wait that returned after the client gave up) isn't lost.
        rows = conn.execute("SELECT * FROM channel_replies WHERE target=? AND id=? AND final=1 ORDER BY seq",
                            (target, mid)).fetchall()
        if rows:
            note = "Already read; shown again because you asked for this message by id. " + note
    lines = [f"#{r['id']} reply {r['seq']} ({'final' if r['final'] else 'interim'}, {r['at']}): {r['text']}" for r in rows]
    if chat_rows:
        shown, already_read = talk.read_chat_replies(conn, who, chat_rows)
        if not rows or not already_read:
            if not rows and already_read:
                note = "Already read; shown again because you asked for this message by id. " + note
            lines.extend(
                f"#{mid} chat reply #{r['id']} (final, {r['created']}): {r['body']}"
                for r in shown
            )
    if lines:
        lines.insert(0, note)
    return "\n".join(([status] if status else []) + lines) or "No unread replies."


def handle(action, ctx, args, *, legacy=False):
    who = agent_name(ctx.caller)
    if action == "wait_for_bot_reply":
        return wait(ctx, args, who)
    try:
        with ctx.board.db.transaction() as conn:
            if action in {"receive_channel", "reply_on_channel"} and is_paused(conn, who):
                raise ValueError(PAUSED)
            if action == "receive_channel":
                return receive(conn, who, args), False
            if action == "reply_on_channel":
                return reply(conn, who, args), False
            bot = args.get("bot")
            if not isinstance(bot, str):
                raise ValueError("Provide the recipient handle.")
            target = target_for(conn, who, bot)
            if action == "message_bot":
                return enqueue(conn, target, who, args, legacy=legacy, require_project=True), False
            mid = number(args.get("id")) if action == "check_bot_reply" else None
            return read(conn, target, who, mid), False
    except ValueError as exc:
        return str(exc), True


def wait(ctx, args, who):
    """Hold the call until message #id has its final reply (or timeout_s passes), then read like check_bot_reply."""
    try:
        timeout = longpoll.timeout_arg(args)
        bot, mid = args.get("bot"), number(args.get("id"))
        if not isinstance(bot, str):
            raise ValueError("Provide the recipient handle.")
        with ctx.board.db.transaction() as conn:
            target = target_for(conn, who, bot)
            if not conn.execute("SELECT 1 FROM channel_messages WHERE target=? AND id=?", (target, mid)).fetchone():
                raise ValueError("Unknown message number.")

        def final_reply():  # interim replies don't count; a final reply or a chat answer closes the wait
            with ctx.board.db.transaction() as conn:
                row = conn.execute("SELECT closed FROM channel_messages WHERE target=? AND id=?", (target, mid)).fetchone()
                if row is None or row["closed"] is not None:
                    return True
                return bool(talk.chat_replies_for_mail(conn, target, mid, caller=who))

        if not longpoll.wait(final_reply, timeout):
            return f"pending: no final reply to #{mid} within {timeout} s. Wait again or use check_bot_reply.", False
        return handle("check_bot_reply", ctx, {"bot": bot, "id": mid})
    except (ValueError, longpoll.Busy) as exc:
        return str(exc), True


def _tool(name, description, fields, required, scope):
    types = {"bot": "string", "request_id": "string", "id": "integer", "text": "string", "final": "boolean"}
    props = {key: longpoll.TIMEOUT_SCHEMA if key == "timeout_s" else {"type": types[key]} for key in fields}
    if name == "message_bot":
        props["project"] = {"type":"integer","minimum":1}
    schema = {"type": "object", "properties": props,
              "required": required, "additionalProperties": False}
    return McpTool(name, name.replace("_", " ").capitalize(), description, schema,
                   lambda ctx, args: handle(name, ctx, args), scope, OWNER, read_only=False, audit_args=False)


TOOLS = [
    _tool("message_bot", "Queue a request for an allowed bot in an open project. Give its project ID for a new request. Prefer send_chat. "
          "Queued means stored in its mailbox. Check acceptance with check_bot_reply. Reuse the same request_id when retrying. "
          "Aim for 400 characters; messages allow 2,000.",
          ["bot", "text", "request_id"], ["bot", "text", "request_id"], SEND),
    _tool("check_bot_reply", "Read new replies to one message and advance your cursor. When the message is done and "
          "nothing is new, its final replies are shown again.", ["bot", "id"], ["bot", "id"], SEND),
    _tool("wait_for_bot_reply", f"Wait (up to timeout_s, default {longpoll.DEFAULT_WAIT_S}, max {longpoll.MAX_WAIT_S}) "
          "until one message has its final reply, then return its unread replies like check_bot_reply. Interim "
          "replies don't end the wait. On timeout returns 'pending'; wait again or use check_bot_reply. If a wait "
          "was cut off on your side, check_bot_reply still returns the final reply.",
          ["bot", "id", "timeout_s"], ["bot", "id"], SEND),
    _tool("read_bot_inbox", "Read the next page of unread replies for an allowed recipient.", ["bot"], ["bot"], SEND),
    _tool("receive_channel", "List outstanding message IDs, or accept and read one by id.", ["id"], [], REPLY),
    _tool("reply_on_channel", "Answer an open request in your own mailbox. Aim for 400 characters; messages allow 2,000.",
          ["id", "text", "final"], ["id", "text"], REPLY),
]


def setup(app):
    from homebase.mcp_server import MCP_DB

    with app[MCP_DB].transaction() as conn:
        install(conn)


def register(reg):
    reg.add_scope(SEND, "send requests and read replies from allowed bots", include_in_all=False)
    reg.add_scope(REPLY, "pull and answer your own channel requests", include_in_all=False)
    reg.add_mcp_tools(TOOLS)
    reg.on_mcp_startup(setup)
