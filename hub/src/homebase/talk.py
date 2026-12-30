"""Project conversations. Writes and delivery receipts share the caller's transaction."""
from __future__ import annotations
from pathlib import Path

from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
import re
import time
import unicodedata

LEGACY_PROJECT = 1
SYSTEM_PROJECT = -1
ARCHIVE_CLOSING_MAX = 240
QUIET_ARCHIVE_HOURS = 24
QUIET_ARCHIVE_CLOSING = "Archived by itself after a quiet day."

from homebase import mentions
from homebase.auth import iso, now
from homebase.secret_scan import find_secret

OWNER_MAX_BODY_BYTES = 20 * 1024

_CONFUSABLES = str.maketrans({
    # Cyrillic
    "а": "a", "А": "a", "е": "e", "Е": "e", "о": "o", "О": "o",
    "р": "p", "Р": "p", "с": "c", "С": "c", "х": "x", "Х": "x",
    "у": "y", "У": "y", "к": "k", "К": "k", "ј": "j", "Ј": "j",
    "і": "i", "І": "i", "ѕ": "s", "Ѕ": "s", "ԁ": "d", "ԝ": "w",
    "һ": "h", "м": "m", "М": "m", "т": "t", "Т": "t", "в": "b",
    # Greek
    "α": "a", "Α": "a", "ε": "e", "Ε": "e", "ο": "o", "Ο": "o",
    "ρ": "p", "Ρ": "p", "κ": "k", "Κ": "k", "ν": "v", "τ": "t",
    "ι": "i", "Ι": "i", "χ": "x", "Χ": "x",
    # Latin lookalikes
    "ı": "i", "ɡ": "g", "ȷ": "j", "ĸ": "k", "ſ": "s",
})


def _fold_handle(name: str) -> str:
    s = unicodedata.normalize("NFKC", name or "")
    s = "".join(ch for ch in s if unicodedata.category(ch) not in ("Cf", "Mn", "Cc"))
    s = s.translate(_CONFUSABLES).strip().lstrip("@").strip()
    return s.casefold()


def is_owner_impersonation(name, owner=None) -> bool:
    if not isinstance(name, str):
        return False
    if owner is None:
        from homebase import board
        owner = board.OWNER
    folded = _fold_handle(name)
    return bool(folded) and folded == _fold_handle(owner)


def owner_recipients(conn) -> set[str]:
    """Delivery recipients that are the owner. The owner reads in the page and never gets a delivery."""
    from homebase import board
    owners = {board.OWNER}
    owners.update(r[0] for r in conn.execute("SELECT DISTINCT author FROM talk_messages WHERE from_owner=1"))
    for (r,) in conn.execute("SELECT DISTINCT recipient FROM talk_delivery"):
        if is_owner_impersonation(r, board.OWNER):
            owners.add(r)
    return owners


def drop_owner_deliveries(conn) -> None:
    """Remove delivery rows for the owner that an older release queued."""
    for r in owner_recipients(conn):
        conn.execute("DELETE FROM talk_delivery WHERE recipient=?", (r,))


def mark_detail_read(conn, who, mid) -> None:
    """Record that WHO opened the detail payload of MID (blocks withdrawal without inflating whole-message read receipts)."""
    conn.execute("INSERT OR IGNORE INTO talk_detail_reads VALUES(?,?)", (mid, who))


def mark_read(conn, who, messages) -> None:
    """Record that the bot WHO picked these messages up: only in chats it is in, never its own."""
    if is_owner_impersonation(who):
        return
    conn.executemany("""INSERT OR IGNORE INTO talk_reads SELECT m.id,p.bot FROM talk_messages m
        JOIN talk_people p ON p.chat=m.chat AND p.bot=? WHERE m.id=? AND m.author<>p.bot""",
        [(who, mid) for mid in messages])


def mark_owner_read(conn, chat, messages) -> None:
    """Record that the owner's page showed these messages of CHAT."""
    from homebase import board
    conn.executemany("""INSERT OR IGNORE INTO talk_reads SELECT id,? FROM talk_messages
        WHERE id=? AND chat=? AND from_owner=0""", [(board.OWNER, mid, chat) for mid in messages])


def clear_delivery(conn, where, args) -> int:
    """A bot picked these up: keep that as a read and drop the pending deliveries (talk_delivery AS d)."""
    conn.execute(f"""INSERT OR IGNORE INTO talk_reads SELECT d.message,d.recipient FROM talk_delivery d
        JOIN talk_messages t ON t.id=d.message JOIN talk_people p ON p.chat=t.chat AND p.bot=d.recipient
        WHERE {where}""", args)
    conn.execute(f"""DELETE FROM talk_delivery_claims WHERE (recipient,message) IN
        (SELECT d.recipient,d.message FROM talk_delivery d WHERE {where})""", args)
    return conn.execute(f"DELETE FROM talk_delivery AS d WHERE {where}", args).rowcount


def check_not_owner(who) -> None:
    if is_owner_impersonation(who):
        raise ValueError("No MCP tool may write as the hub owner.")


def resolve_known_bot(conn, name, notifier=None):
    if not isinstance(name, str) or not name.strip() or is_owner_impersonation(name):
        return None
    raw = name.strip().lstrip("@")
    if not raw or raw.casefold() == "everyone":
        return None
    row = conn.execute(
        "SELECT profile FROM bot_profiles WHERE lower(handle)=lower(?) OR lower(profile)=lower(?) ORDER BY lower(handle)=lower(?) DESC",
        (raw, raw, raw),
    ).fetchone()
    if row:
        return row[0]
    row = conn.execute("SELECT name FROM mcp_agents WHERE lower(name)=lower(?)", (raw,)).fetchone()
    if row:
        return row[0]
    for alias in mentions.caller_handles(raw, notifier):
        row = conn.execute("SELECT profile FROM bot_profiles WHERE lower(profile)=lower(?) OR lower(handle)=lower(?)", (alias, alias)).fetchone()
        if row:
            return row[0]
        row = conn.execute("SELECT name FROM mcp_agents WHERE lower(name)=lower(?)", (alias,)).fetchone()
        if row:
            return row[0]
    return None


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def label(value):
    require(isinstance(value, str) and 0 < len(value.strip()) <= 120 and not find_secret(value),
            "Provide a short name without credentials.")
    return " ".join(value.split())


def profile(conn, name, notifier=None):
    require(isinstance(name, str), "Expected a bot handle.")
    row = conn.execute("SELECT profile FROM bot_profiles WHERE handle=? OR profile=? ORDER BY handle=? DESC",
                       (name, name, name)).fetchone()
    if not row:
        row = conn.execute("SELECT name FROM mcp_agents WHERE name=?", (name,)).fetchone()
    if not row:
        for alias in mentions.caller_handles(name, notifier):
            row = conn.execute("SELECT name FROM mcp_agents WHERE name=?", (alias,)).fetchone()
            if row:
                break
    require(row, "Unknown bot.")
    return row[0]


def members(conn, project):
    return {r[0] for r in conn.execute("SELECT bot FROM talk_members WHERE project=?", (project,))}


def people(conn, chat):
    return {r[0] for r in conn.execute("SELECT bot FROM talk_people WHERE chat=?", (chat,))}


def reserve_ids(conn, floor=0):
    """Never reuse an old mailbox ID. No history is copied or marked read."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='channel_sequences'").fetchone():
        floor = max(floor, conn.execute("SELECT coalesce(max(last_id),0) FROM channel_sequences").fetchone()[0],
                    conn.execute("SELECT coalesce(max(id),0) FROM channel_messages").fetchone()[0])
    if floor:
        conn.execute("""INSERT INTO sqlite_sequence(name,seq) SELECT 'talk_messages',?
            WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name='talk_messages')""", (floor,))
        conn.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='talk_messages'", (floor,))


def restore_receipts(conn):
    """Honor acceptances and reads made by the old app during rollback."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='channel_reads'").fetchone():
        return
    clear_delivery(conn, """EXISTS (
        SELECT 1 FROM talk_messages m JOIN channel_messages q ON q.target=m.target AND q.id=m.mail_id
        LEFT JOIN channel_reads r ON r.target=q.target AND r.id=q.id AND r.reader=d.recipient
        WHERE m.id=d.message AND ((m.seq=0 AND q.accepted=1) OR (m.seq>0 AND m.seq<=r.seq)))""", ())


def standing(conn, who):
    """Keep legacy work claims usable without creating a catch-all board thread."""
    reserve_ids(conn)
    conn.execute("INSERT OR IGNORE INTO talk_projects(id,name,lead,thread) VALUES(1,'Small changes',?,0)", (who,))
    conn.execute("INSERT OR IGNORE INTO talk_members SELECT 1,profile FROM bot_profiles")
    conn.execute("INSERT OR IGNORE INTO talk_members SELECT 1,name FROM mcp_agents WHERE instr(scope,'board:')>0 OR scope='all'")
    conn.execute("INSERT OR IGNORE INTO talk_members VALUES(1,?)", (who,))


def _project_name_key(name):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", name).casefold()))


def create(conn, who, name, thread, bots, notifier=None, memory=None, *, goal=None):
    require(isinstance(bots, list), "List the project bots.")
    team = {profile(conn, b, notifier) for b in bots} | {who}
    from homebase import board, handoffs

    name = label(name)
    require((thread is None) != (goal is None), "Give a goal for a new board thread, or name an existing thread.")
    if thread is not None:
        row = conn.execute("""SELECT author FROM board_posts WHERE id=? AND reply_to IS NULL
            AND status='open' AND audience='board'""", (thread,)).fetchone()
        require(row and row["author"] in (who, board.OWNER), "Use your own or the owner's open board thread.")
        require(not conn.execute("SELECT 1 FROM talk_projects WHERE thread=?", (thread,)).fetchone(), "Thread in use.")
    if memory is not None:
        handoffs.check_name(memory)
        require(conn.execute("SELECT 1 FROM handoffs WHERE name=?", (memory,)).fetchone(),
                "Name an existing memory to link it for reading.")
    key = _project_name_key(name)
    require(key, "Provide a short name with letters or numbers.")
    for row in conn.execute("""SELECT p.id,p.name,p.thread FROM talk_projects p
        JOIN board_posts b ON b.id=p.thread WHERE p.id>1 AND p.finished IS NULL AND b.status='open'
        AND b.reply_to IS NULL AND b.audience='board'"""):
        existing = _project_name_key(row["name"])
        similar = (min(len(existing), len(key)) >= 8 and re.findall(r"\d+", key) == re.findall(r"\d+", existing)
                   and SequenceMatcher(None, existing, key).ratio() >= 0.88)
        require(key != existing and not similar,
                f"Similar open project {row['id']} ({row['name']}) on board thread #{row['thread']}.")
    if thread is None:
        title, body = board._post_text(name, goal)
        board.check_agent_limits(title)
        board.check_agent_limits(body)
        stamp = iso(now())
        thread = conn.execute("""INSERT INTO board_posts(author,channel,title,body,created_at,last_activity_at,via)
            VALUES (?,'general',?,?,?,?,'mcp')""", (who, title, body, stamp, stamp)).lastrowid
    standing(conn, who)
    pid = conn.execute("INSERT INTO talk_projects(name,lead,thread,memory,memory_created) VALUES(?,?,?,?,0)",
                       (name, who, thread, memory)).lastrowid
    conn.executemany("INSERT INTO talk_members VALUES(?,?)", [(pid, b) for b in team])
    return pid


def project_for(conn, pid, who):
    row = conn.execute("SELECT * FROM talk_projects WHERE id=? AND finished IS NULL", (pid,)).fetchone()
    require(row and who in members(conn, pid), "Open project membership required.")
    return row


def open_board_project(conn, pid, who):
    require(type(pid) is int and pid > LEGACY_PROJECT,
            "Choose an open project with a board thread. Use create_project to start one.")
    row = conn.execute("""SELECT p.* FROM talk_projects p JOIN board_posts b ON b.id=p.thread
        WHERE p.id=? AND p.finished IS NULL AND b.status='open' AND b.reply_to IS NULL AND b.audience='board'""",
                       (pid,)).fetchone()
    require(row and who in members(conn, pid), "Choose a project you belong to with an open board thread.")
    return row


def open_project_choice_error(conn, team, *, by="project"):
    candidates = [p for p in conn.execute(
        """SELECT p.id,p.name,p.thread FROM talk_projects p JOIN board_posts b ON b.id=p.thread
        WHERE p.id>? AND p.finished IS NULL AND b.status='open' AND b.reply_to IS NULL
        AND b.audience='board' ORDER BY p.id""", (LEGACY_PROJECT,))
        if team <= members(conn, p["id"])]
    listing = ", ".join(f"{p['id']} ({p['name']}, board #{p['thread']})" for p in candidates)
    matches = f"Matching projects: {listing}." if listing else "No matching open projects."
    return f"Choose an open project by {by}. {matches} Use create_project with a name, goal and bots to start one."


def resolve_open_project(conn, who, team, *, pid=None, thread=None, by="project"):
    """Validate an open board-backed project for a new bot conversation, or refuse with matching options."""
    if thread is not None:
        row = conn.execute("""SELECT p.id FROM talk_projects p JOIN board_posts b ON b.id=p.thread
            WHERE p.thread=? AND p.id>? AND p.finished IS NULL AND b.status='open'
            AND b.reply_to IS NULL AND b.audience='board'""", (thread, LEGACY_PROJECT)).fetchone()
        require(row, f"No open project for board thread #{thread}.")
        chosen = row[0]
        require(pid is None or pid == chosen, "project and thread point to different projects.")
        open_board_project(conn, chosen, who)
        return chosen
    if pid is None or (type(pid) is int and pid <= LEGACY_PROJECT):
        raise ValueError(open_project_choice_error(conn, team, by=by))
    open_board_project(conn, pid, who)
    return pid


def open_chat(conn, pid, who, team, title):
    if pid != SYSTEM_PROJECT:
        open_board_project(conn, pid, who)
    require(who in team and team <= members(conn, pid), "Choose bots on this project.")
    chat = conn.execute("INSERT INTO talk_chats(project,title,lead) VALUES(?,?,?)",
                        (pid, label(title), who)).lastrowid
    conn.executemany("INSERT INTO talk_people VALUES(?,?)", [(chat, b) for b in team])
    return chat


def move_legacy_chat(conn, who, chat, pid, *, as_owner=False):
    row = conn.execute("SELECT project,lead FROM talk_chats WHERE id=?", (chat,)).fetchone()
    require(row and row["project"] == LEGACY_PROJECT, "Choose an existing Small changes chat.")
    require(as_owner or who == row["lead"], "Only the chat opener or owner can move it.")
    if as_owner:
        require(type(pid) is int and pid > LEGACY_PROJECT and conn.execute(
            """SELECT 1 FROM talk_projects p JOIN board_posts b ON b.id=p.thread
            WHERE p.id=? AND p.finished IS NULL AND b.status='open' AND b.reply_to IS NULL
            AND b.audience='board'""", (pid,)).fetchone(),
            "Choose an open project with a board thread.")
    else:
        open_board_project(conn, pid, who)
    require(people(conn, chat) - owner_recipients(conn) <= members(conn, pid),
            "Add the chat's bots to the destination project before moving it.")
    conn.execute("UPDATE talk_chats SET project=?,origin_project=coalesce(origin_project,?) WHERE id=?",
                 (pid, LEGACY_PROJECT, chat))
    conn.execute("UPDATE talk_work SET project=? WHERE chat=?", (pid, chat))
    return {"chat": chat, "project": pid}


def update_project_bots(conn, who, pid, add, remove, notifier=None, *, as_owner=False):
    """The project lead or board owner updates the team without exposing old chats to new members."""
    project = conn.execute("SELECT lead FROM talk_projects WHERE id=? AND id>1 AND finished IS NULL", (pid,)).fetchone()
    require(project and (as_owner or project["lead"] == who), "Only the project lead or owner can change its bots.")
    require(isinstance(add, list) and isinstance(remove, list) and (add or remove), "List bots to add or remove.")
    added = {profile(conn, name, notifier) for name in add}
    removed = {profile(conn, name, notifier) for name in remove}
    require(not added & removed, "A bot cannot be added and removed together.")
    require(project["lead"] not in removed, "Choose a different lead before removing this one.")
    conn.executemany("INSERT OR IGNORE INTO talk_members VALUES(?,?)", [(pid, bot) for bot in added])
    in_project = "SELECT id FROM talk_chats WHERE project=?"
    for bot in removed:
        conn.execute("DELETE FROM talk_members WHERE project=? AND bot=?", (pid, bot))
        conn.execute(f"DELETE FROM talk_people WHERE chat IN ({in_project}) AND bot=?", (pid, bot))
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='channel_messages'").fetchone():
            conn.execute("""UPDATE channel_messages SET closed=? WHERE target=? AND closed IS NULL AND id IN
                (SELECT mail_id FROM talk_messages WHERE chat IN (""" + in_project + ") AND target=?)",
                         (int(time.time()), bot, pid, bot))
        for table in ("talk_delivery_claims", "talk_woken", "talk_delivery"):
            conn.execute(f"DELETE FROM {table} WHERE recipient=? AND message IN "
                         f"(SELECT id FROM talk_messages WHERE chat IN ({in_project}))", (bot, pid))
        conn.execute("DELETE FROM talk_check_patches WHERE project=? AND reviewer=?", (pid, bot))
    return {"project": pid, "bots": sorted(members(conn, pid))}


def _tagged(conn, bots, names, notifier=None) -> set[str]:
    """The BOTS that the @handles in NAMES tag: by name, handle or group, @everyone included."""
    handles = dict(conn.execute("SELECT profile,handle FROM bot_profiles"))
    return {b for b in bots if names & (mentions.notification_handles(b, notifier)
                                        | mentions.notification_handles(handles.get(b) or b, notifier))}


def recipients(conn, team, who, text, parent_author=None, notifier=None) -> set[str]:
    """The bots a message from the bot WHO wakes. Tags decide, in a chat of any size."""
    names = set(mentions.parse_mentions(text))
    others = team - {who}
    tagged = _tagged(conn, others, names, notifier)
    if tagged or any(resolve_known_bot(conn, n, notifier) not in (None, who) for n in names):
        return tagged  # a tag of a bot outside the chat wakes nobody here
    if any(is_owner_impersonation(n) for n in names):
        return set()
    if parent_author and parent_author != who:
        # Homebase's own step messages (jobs.py): nobody picks an answer up. The owner gets no delivery.
        return set() if parent_author == "hub-jobs" else {parent_author}
    return others if len(team) == 2 else set()


def _since_summary(conn, chat):
    count, chars = conn.execute("""SELECT count(*), coalesce(sum(length(m.body)+coalesce(length(m.detail),0)),0)
        FROM talk_messages m JOIN talk_chats c ON c.id=m.chat
        WHERE m.chat=? AND m.id>c.through_id AND m.from_owner=0""", (chat,)).fetchone()
    return count, chars


def summary_state(conn, chat):
    count, chars = _since_summary(conn, chat)
    if count >= 40 or chars >= 32000:
        return "required"
    return "due" if count >= 8 or chars >= 8000 else "current"


def summary_info(conn, chat):
    row = conn.execute("""SELECT c.lead, p.lead, c.summary, c.through_id,
        (SELECT max(id) FROM talk_messages WHERE chat=c.id) AS latest_id
        FROM talk_chats c JOIN talk_projects p ON p.id=c.project WHERE c.id=?""", (chat,)).fetchone()
    if not row:
        return None
    return {
        "state": summary_state(conn, chat),
        "opener": row[0],
        "project_lead": row[1],
        "summary": row[2],
        "through_id": row[3] or 0,
        "latest_id": row[4] or 0,
    }


def summarize(conn, who, chat, message, body):
    """Save a <= 1,200-char rolling summary through the latest message ID. Messages stay intact."""
    row = conn.execute("""SELECT c.lead, p.lead, c.archived, max(m.id) FROM talk_chats c
        JOIN talk_projects p ON p.id=c.project LEFT JOIN talk_messages m ON m.chat=c.id
        WHERE c.id=? GROUP BY c.id""", (chat,)).fetchone()
    require(row and row[2] is None and row[3] is not None and who in row[:2] and row[3] == message,
            "Chat opener or project lead and latest message ID required.")
    from homebase import board
    from homebase.bot_usage import check_text_and_plugins
    board._post_text("", body)
    board.check_agent_limits(body)
    if check_text_and_plugins("chat", body):
        raise ValueError("Restricted chat content.")
    conn.execute("UPDATE talk_chats SET summary=?, through_id=? WHERE id=?", (body, row[3], chat))
    return {"chat": chat, "through_id": row[3], "summary_state": "current"}


def _reopen_if_archived(conn, row):
    """Keep the chat in its original project when a participant follows up."""
    if not row["archived"]:
        return row
    chat = row["id"]
    conn.execute("UPDATE talk_chats SET archived=NULL, closing=NULL WHERE id=?", (chat,))
    return conn.execute("SELECT * FROM talk_chats WHERE id=?", (chat,)).fetchone()


def send(conn, chat, who, body, *, parent=None, detail=None, request=None, board_id=None,
         target=None, mail_id=None, seq=None, created=None, notifier=None):
    row = conn.execute("SELECT * FROM talk_chats WHERE id=?", (chat,)).fetchone()
    team = people(conn, chat)
    require(row and who in team, "Open chat membership required.")
    if row["archived"]:
        row = _reopen_if_archived(conn, row)
    ask = None
    if parent is not None:
        ask = conn.execute("SELECT author FROM talk_messages WHERE id=? AND chat=?", (parent, chat)).fetchone()
        require(ask, "Answer a message in this chat.")
    dest = recipients(conn, team, who, body, ask and ask[0], notifier)
    if target and seq is not None:  # direct mail always reaches its addressee, and its answer the asker
        dest.add(target if seq == 0 else ask[0])
    from homebase.board import CHAT_MAX_BODY_CHARS, check_agent_limits
    from homebase.bot_usage import check_text_and_plugins
    check_agent_limits(body, label="Chat messages", limit=CHAT_MAX_BODY_CHARS)
    if check_text_and_plugins("chat",body) or (detail and check_text_and_plugins("detail",detail)):
        raise ValueError("Restricted chat content.")
    count, chars = _since_summary(conn, chat)
    if count >= 40 or chars + len(body) + len(detail or "") > 32000:
        latest = conn.execute("SELECT max(id) FROM talk_messages WHERE chat=?", (chat,)).fetchone()[0]
        raise ValueError(
            f"Summary required. {row['lead']} (chat opener) or the project lead must call "
            f"summarize_chat(chat={chat}, message={latest}, text=...) before sending more messages."
        )
    mid = conn.execute("""INSERT INTO talk_messages(chat,author,body,created,parent,detail,request,board_id,target,mail_id,seq,from_owner)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,0)""", (chat, who, body, created or iso(now()), parent, detail, request,
                                          board_id, target, mail_id, seq)).lastrowid
    drop_owner_deliveries(conn)
    owners = owner_recipients(conn)
    conn.executemany("INSERT INTO talk_delivery VALUES(?,?)",
                     [(b, mid) for b in dest - {who} if b not in owners and not is_owner_impersonation(b)])
    return mid


def send_owner(conn, chat, body, *, request=None, parent=None, notifier=None):
    """Save a message authored by the setup owner. Always saves, never subject to bot limits."""
    from homebase import board
    require(isinstance(body, str) and body.strip(), "Message required.")
    require(len(body.encode("utf-8")) <= OWNER_MAX_BODY_BYTES, "Messages are at most 20 KB.")
    row = conn.execute("SELECT * FROM talk_chats WHERE id=?", (chat,)).fetchone()
    require(row, "Unknown chat.")
    who = board.OWNER
    req = None
    if request is not None and str(request).strip():
        req = label(str(request))
        old = conn.execute("SELECT * FROM talk_messages WHERE author=? AND request=?", (who, req)).fetchone()
        if old:
            require(old["chat"] == chat and old["body"] == body and old["parent"] == parent, "Request ID in use.")
            targets = [r[0] for r in conn.execute("SELECT recipient FROM talk_owner_targets WHERE message=? ORDER BY recipient", (old["id"],))]
            return {"chat": chat, "message": old["id"], "duplicate": True, "targets": targets, "added": [], "from_owner": True}
    if row["archived"]:
        row = _reopen_if_archived(conn, row)
    if parent is not None:
        ask = conn.execute("SELECT 1 FROM talk_messages WHERE id=? AND chat=?", (parent, chat)).fetchone()
        require(ask, "Answer a message in this chat.")
    team = people(conn, chat)
    orig_bots = {b for b in team if b != who}
    raw_mentions = mentions.parse_mentions(body)
    mentioned_bots = set()
    added = []
    for m in raw_mentions:
        if m.casefold() == "everyone" or is_owner_impersonation(m, who):
            continue
        bot = resolve_known_bot(conn, m, notifier)
        if bot and not is_owner_impersonation(bot, who):
            mentioned_bots.add(bot)
            if bot not in team:
                conn.execute("INSERT OR IGNORE INTO talk_members(project,bot) VALUES(?,?)", (row["project"], bot))
                conn.execute("INSERT OR IGNORE INTO talk_people(chat,bot) VALUES(?,?)", (chat, bot))
                team.add(bot)
                added.append(bot)
    bot_members = {b for b in team if b != who}
    dest = mentioned_bots | _tagged(conn, bot_members, set(raw_mentions), notifier)
    if not dest:  # no tag: the chat's lead, or the project's
        proj = conn.execute("SELECT lead FROM talk_projects WHERE id=?", (row["project"],)).fetchone()
        lead = next((b for b in (row["lead"], proj and proj[0]) if b in bot_members), None)
        # A pair with no lead in it still has to hear the owner.
        dest = {lead} if lead else set(bot_members) if len(bot_members) <= 2 else set()
    drop_owner_deliveries(conn)
    owners = owner_recipients(conn)
    dest = {b for b in dest if b not in owners and not is_owner_impersonation(b, who)}
    mid = conn.execute(
        """INSERT INTO talk_messages(chat,author,body,created,parent,request,from_owner)
        VALUES(?,?,?,?,?,?,1)""",
        (chat, who, body, iso(now()), parent, req),
    ).lastrowid
    sorted_dest = sorted(dest)
    if sorted_dest:
        conn.executemany("INSERT OR IGNORE INTO talk_delivery VALUES(?,?)", [(b, mid) for b in sorted_dest])
        conn.executemany("INSERT OR IGNORE INTO talk_owner_targets VALUES(?,?)", [(mid, b) for b in sorted_dest])
    return {"chat": chat, "message": mid, "duplicate": False, "targets": sorted_dest, "added": sorted(added), "from_owner": True}


def board_post(conn, post, detail, project, parent, notifier=None):
    """Compatibility posts retain the old IDs, replies, webhooks and seen protocol."""
    who = post["author"]
    pid = project
    previous = conn.execute("SELECT id,chat FROM talk_messages WHERE board_id=?", (parent,)).fetchone()
    if previous:
        chat = previous["chat"]
        pid = conn.execute("SELECT project FROM talk_chats WHERE id=?", (chat,)).fetchone()[0]
        project_for(conn, pid, who)
    else:
        if pid is None and parent:
            found = conn.execute("SELECT id FROM talk_projects WHERE thread=?", (post["reply_to"],)).fetchone()
            pid = found["id"] if found else None
        pid = resolve_open_project(conn, who, {who}, pid=pid, by="project")
        chat = open_chat(conn, pid, who, {who}, post["title"][:120])
    team = recipients_from_text(conn, post["body"]) | {who}
    if parent and not previous:
        original = conn.execute("SELECT author FROM board_posts WHERE id=?", (parent,)).fetchone()
        if original and original[0] in members(conn, pid):
            team.add(original[0])
    for n in mentions.parse_mentions(post["body"]):
        team.update(mentions.caller_handles(n, notifier))
    conn.executemany("INSERT OR IGNORE INTO talk_people VALUES(?,?)", [(chat, b) for b in team & members(conn, pid)])
    return send(conn, chat, who, post["body"], parent=previous["id"] if previous else None,
                board_id=post["id"], detail=detail, notifier=notifier, created=post["created_at"])


def recipients_from_text(conn, text):
    names = set(mentions.parse_mentions(text))
    return names | {r[0] for r in conn.execute("SELECT profile,handle FROM bot_profiles") if names.intersection(r)}


def _open_direct_chat(conn, pid, sender, target):
    """Find the open 2-person Direct message chat between sender and target in pid, if one exists."""
    if sender == target:
        return None
    row = conn.execute(
        """SELECT c.id FROM talk_chats c
           WHERE c.project=? AND c.archived IS NULL AND c.title='Direct message'
             AND (SELECT count(*) FROM talk_people p WHERE p.chat=c.id)=2
             AND EXISTS (SELECT 1 FROM talk_people p WHERE p.chat=c.id AND p.bot=?)
             AND EXISTS (SELECT 1 FROM talk_people p WHERE p.chat=c.id AND p.bot=?)
           ORDER BY c.id DESC LIMIT 1""",
        (pid, sender, target),
    ).fetchone()
    return row[0] if row else None


def mailbox(conn, target, mid, seq, pid=None):
    msg = conn.execute("SELECT * FROM channel_messages WHERE target=? AND id=?", (target, mid)).fetchone()
    if seq == 0:
        if pid is None:
            pid = SYSTEM_PROJECT
            conn.execute("INSERT OR IGNORE INTO talk_projects(id,name,lead,thread) VALUES(?, 'Direct messages', ?, ?)",
                         (pid, msg["sender"], pid))
            conn.executemany("INSERT OR IGNORE INTO talk_members VALUES(?,?)",
                             [(pid, msg["sender"]), (pid, target)])
            reserve_ids(conn)
        chat = _open_direct_chat(conn, pid, msg["sender"], target)
        if chat is None:
            chat = open_chat(conn, pid, msg["sender"], {msg["sender"], target}, "Direct message")
        return send(conn, chat, msg["sender"], msg["text"], target=target, mail_id=mid, seq=0,
                    created=iso(datetime.fromtimestamp(msg["created"], timezone.utc)))
    first = conn.execute("SELECT id,chat FROM talk_messages WHERE target=? AND mail_id=? AND seq=0",
                         (target, mid)).fetchone()
    if not first:  # pre-upgrade mail stays in its original inbox
        return
    answer = conn.execute("SELECT * FROM channel_replies WHERE target=? AND id=? AND seq=?",
                          (target, mid, seq)).fetchone()
    return send(conn, first["chat"], target, answer["text"], parent=first["id"], target=target, mail_id=mid,
                seq=seq, created=answer["at"])


def chat_replies_for_mail(conn, target, mail_id, author=None, caller=None):
    """Non-withdrawn chat replies from the addressed bot to a mirrored mailbox message.

    CALLER, when given, must be the original sender of that mailbox message and a member of
    its chat. Anyone else gets nothing, so asking by number cannot return or mark read an
    answer meant for another bot.
    """
    replier = target if author is None else author
    first = conn.execute(
        "SELECT id, chat, author FROM talk_messages WHERE target=? AND mail_id=? AND seq=0",
        (target, mail_id),
    ).fetchone()
    if not first:
        return []
    if caller is not None and (caller != first["author"] or caller not in people(conn, first["chat"])):
        return []
    return conn.execute(
        """SELECT id, author, body, created FROM talk_messages
           WHERE chat=? AND parent=? AND author=? AND mail_id IS NULL AND withdrawn_at IS NULL
           ORDER BY id""",
        (first["chat"], first["id"], replier),
    ).fetchall()


def read_chat_replies(conn, who, replies):
    """Mark unread chat replies read for WHO and clear their deliveries. Returns (rows, already_read)."""
    unread = [
        r for r in replies
        if not conn.execute(
            "SELECT 1 FROM talk_reads WHERE message=? AND reader=?",
            (r["id"], who),
        ).fetchone()
    ]
    if not unread:
        return list(replies), True
    ids = [r["id"] for r in unread]
    mark_read(conn, who, ids)
    placeholders = ",".join("?" for _ in ids)
    clear_delivery(conn, f"d.recipient=? AND d.message IN ({placeholders})", (who, *ids))
    conn.execute(f"DELETE FROM talk_woken WHERE recipient=? AND message IN ({placeholders})", (who, *ids))
    return unread, False


def _addressed_recipients(conn, msg, notifier=None) -> set[str]:
    """Recipients this message is addressed to, used to decide whether anyone addressed has read it."""
    mid = msg["id"]
    is_owner_msg = bool(msg["from_owner"]) or is_owner_impersonation(msg["author"])
    if is_owner_msg:
        dest = {r[0] for r in conn.execute("SELECT recipient FROM talk_owner_targets WHERE message=?", (mid,))}
        dest |= {r[0] for r in conn.execute("SELECT recipient FROM talk_delivery WHERE message=?", (mid,))}
        return dest
    team = people(conn, msg["chat"])
    ask = None
    if msg["parent"] is not None:
        ask = conn.execute(
            "SELECT author, from_owner FROM talk_messages WHERE id=? AND chat=?",
            (msg["parent"], msg["chat"]),
        ).fetchone()
    dest = recipients(conn, team, msg["author"], msg["body"], ask and ask["author"], notifier)
    if ask and ask["from_owner"]:
        dest |= {ask["author"]} | owner_recipients(conn)
    if any(is_owner_impersonation(m) for m in mentions.parse_mentions(msg["body"])):
        dest |= owner_recipients(conn)
    dest |= {r[0] for r in conn.execute("SELECT recipient FROM talk_delivery WHERE message=?", (mid,))}
    dest.discard(msg["author"])
    if not dest:
        owners = owner_recipients(conn)
        dest = {b for b in team if b != msg["author"] and b not in owners and not is_owner_impersonation(b)}
    return dest



_FILE_QUEUE_ROOT = "claudebot"


def withdrawn_line(by) -> str:
    return f"Withdrawn by {by}."


def _db_file(conn) -> str:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return row[2] or ""
    return ""


def _file_queue_state(conn, msg) -> dict:
    """For a file-backed bot, see whether its own queue still holds this message and whether that queue shows it was read."""
    import json
    target = msg["target"] or ""
    if not target.startswith("file:"):
        return {"paths": [], "read": False}
    db_file = _db_file(conn)
    if not db_file:
        raise ValueError("Cannot withdraw: this message is in a bot queue that cannot be updated.")
    profile = target[len("file:"):]
    row = conn.execute("SELECT handle FROM bot_profiles WHERE profile=?", (profile,)).fetchone()
    handle = row[0] if row else ""
    if not handle or "/" in handle or handle in (".", ".."):
        raise ValueError("Cannot withdraw: this message is in a bot queue that cannot be updated.")
    folder = Path(db_file).resolve().parent / "duet"
    if handle != _FILE_QUEUE_ROOT:
        folder = folder / handle
    paths = []
    read = False
    messages = folder / "messages.jsonl"
    inbox = folder / "inbox.json"
    if messages.is_file():
        paths.append(messages)
    if inbox.is_file():
        paths.append(inbox)
        try:
            data = json.loads(inbox.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError("Cannot withdraw: this message is in a bot queue that cannot be updated.")
        for replies in data.values():
            if not isinstance(replies, list):
                continue
            for reply in replies:
                if isinstance(reply, dict) and reply.get("chat_message") == msg["id"]:
                    if reply.get("read") or reply.get("read_by") or reply.get("shown"):
                        read = True
    return {"paths": paths, "read": read}


def _file_queue_folder(conn, msg) -> Path | None:
    target = msg["target"] or ""
    if not target.startswith("file:"):
        return None
    db_file = _db_file(conn)
    if not db_file:
        raise ValueError("Cannot withdraw: this message is in a bot queue that cannot be updated.")
    profile = target[len("file:"):]
    row = conn.execute("SELECT handle FROM bot_profiles WHERE profile=?", (profile,)).fetchone()
    handle = row[0] if row else ""
    if not handle or "/" in handle or handle in (".", ".."):
        raise ValueError("Cannot withdraw: this message is in a bot queue that cannot be updated.")
    folder = Path(db_file).resolve().parent / "duet"
    if handle != _FILE_QUEUE_ROOT:
        folder = folder / handle
    return folder


def file_queue_lock_path(db, mid) -> Path | None:
    """Return the queue .lock path for MID if it is a file-backed message, without holding the DB open."""
    with db.connect() as conn:
        msg = conn.execute("SELECT target FROM talk_messages WHERE id=?", (mid,)).fetchone()
        if not msg:
            return None
        try:
            folder = _file_queue_folder(conn, msg)
        except ValueError:
            return None
    if folder is None or not folder.is_dir():
        return None
    return folder / ".lock"


def _file_queue_hide(paths, mid, line, *, already_locked: bool = False) -> None:
    """Replace the queued text with the withdrawn line, keeping the original beside it."""
    import fcntl
    import json
    import os
    for path in paths:
        fd = None
        if not already_locked:
            lock_path = path.parent / ".lock"
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            if path.name == "messages.jsonl":
                try:
                    lines = path.read_text(encoding="utf-8").splitlines()
                except FileNotFoundError:
                    continue
                changed = False
                out = []
                for raw in lines:
                    if not raw.strip():
                        continue
                    entry = json.loads(raw)
                    if entry.get("chat_message") == mid and not entry.get("withdrawn"):
                        entry["original_text"] = entry.get("text", "")
                        entry["text"] = line
                        entry["withdrawn"] = True
                        changed = True
                    out.append(json.dumps(entry))
                if changed:
                    tmp = path.with_name(path.name + ".tmp")
                    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, path)
            elif path.name == "inbox.json":
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    continue
                changed = False
                for replies in data.values():
                    if not isinstance(replies, list):
                        continue
                    for reply in replies:
                        if isinstance(reply, dict) and reply.get("chat_message") == mid and not reply.get("withdrawn"):
                            reply["original_text"] = reply.get("text", "")
                            reply["text"] = line
                            reply["withdrawn"] = True
                            changed = True
                if changed:
                    tmp = path.with_name(path.name + ".tmp")
                    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, path)
        finally:
            if fd is not None:
                os.close(fd)


def withdraw_in_db(db, who, mid, *, as_owner: bool = False, notifier=None) -> dict:
    """Withdraw MID acquiring any file-queue .lock BEFORE the DB transaction (matching duet.py lock order)."""
    import fcntl
    import os
    lock_path = file_queue_lock_path(db, mid)
    fd = None
    if lock_path is not None:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with db.transaction() as conn:
            return withdraw(conn, who, mid, as_owner=as_owner, notifier=notifier, _queue_locked=(fd is not None))
    finally:
        if fd is not None:
            os.close(fd)


def withdraw(conn, who, mid, *, as_owner: bool = False, notifier=None, _queue_locked: bool = False) -> dict:
    """Take back an unread message: drop queued alerts and leave a visible withdrawn line."""
    from homebase import board

    msg = conn.execute("SELECT * FROM talk_messages WHERE id=?", (mid,)).fetchone()
    if not msg:
        raise LookupError("Unknown message.")
    is_owner_msg = bool(msg["from_owner"]) or is_owner_impersonation(msg["author"])
    if as_owner:
        require(is_owner_msg, "You can only withdraw your own messages.")
        actor = board.OWNER
    else:
        check_not_owner(who)
        require(who in people(conn, msg["chat"]), "Chat membership required.")
        if is_owner_msg:
            raise ValueError(f"Only {board.OWNER} can withdraw {board.OWNER}'s messages.")
        require(msg["author"] == who, "Only the sender can withdraw their own message.")
        actor = who
    require(not msg["withdrawn_at"], "Message was already withdrawn.")
    if msg["board_id"]:
        raise ValueError("Cannot withdraw a message mirrored from the board. The board post stays.")
    if msg["mail_id"] and (msg["seq"] or 0) > 0 and msg["target"] and not msg["target"].startswith("file:"):
        raise ValueError("Cannot withdraw a channel reply mirror. Send a correction as a new message.")
    if conn.execute("SELECT 1 FROM talk_delivery_claims WHERE message=? LIMIT 1", (mid,)).fetchone():
        raise ValueError("Cannot withdraw: delivery is already in progress. Send a correction as a new message.")
    addressed = _addressed_recipients(conn, msg, notifier=notifier)
    readers = {r[0] for r in conn.execute("SELECT reader FROM talk_reads WHERE message=?", (mid,))}
    readers |= {r[0] for r in conn.execute("SELECT reader FROM talk_detail_reads WHERE message=?", (mid,))}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='talk_reply_offsets'").fetchone():
        # A continuation offset means an earlier chunk of this reply was already shown.
        readers |= {r[0] for r in conn.execute(
            "SELECT reader FROM talk_reply_offsets WHERE message=? AND shown>0", (mid,))}
    read_by = sorted(readers & addressed)
    if read_by:
        raise ValueError(
            f"Cannot withdraw: already read by {', '.join(read_by)}. Send a correction as a new message."
        )
    if conn.execute(
        "SELECT 1 FROM talk_messages WHERE parent=? AND withdrawn_at IS NULL LIMIT 1", (mid,)
    ).fetchone():
        raise ValueError("Cannot withdraw: already answered. Send a correction as a new message.")
    if msg["mail_id"] and msg["seq"] == 0 and msg["target"] and not msg["target"].startswith("file:"):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='channel_messages'").fetchone():
            cm = conn.execute(
                "SELECT accepted, closed FROM channel_messages WHERE target=? AND id=?",
                (msg["target"], msg["mail_id"]),
            ).fetchone()
            if cm and (cm["accepted"] or cm["closed"] is not None):
                raise ValueError("Cannot withdraw: already read. Send a correction as a new message.")
    file_hit = _file_queue_state(conn, msg)
    if file_hit["read"]:
        raise ValueError("Cannot withdraw: already read. Send a correction as a new message.")
    when = iso(now())
    line = f"Withdrawn by {actor}."
    conn.execute(
        "UPDATE talk_messages SET withdrawn_at=?, withdrawn_by=? WHERE id=?",
        (when, actor, mid),
    )
    alerts_cleared = conn.execute("DELETE FROM talk_delivery WHERE message=?", (mid,)).rowcount
    conn.execute("DELETE FROM talk_woken WHERE message=?", (mid,))
    if file_hit["paths"]:
        _file_queue_hide(file_hit["paths"], mid, line, already_locked=_queue_locked)
    if msg["mail_id"] and msg["seq"] == 0 and msg["target"] and not msg["target"].startswith("file:"):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='channel_messages'").fetchone():
            conn.execute(
                "UPDATE channel_messages SET closed=? WHERE target=? AND id=? AND accepted=0 AND closed IS NULL",
                (int(time.time()), msg["target"], msg["mail_id"]),
            )
    return {
        "message": mid,
        "chat": msg["chat"],
        "withdrawn": True,
        "withdrawn_by": actor,
        "withdrawn_at": when,
        "alerts_cleared": alerts_cleared,
        "body": line,
    }


def pending(conn, who):
    if is_owner_impersonation(who):
        return []
    query = """SELECT m.id,m.chat,m.author,m.mail_id,m.seq,m.board_id,m.from_owner,
        (SELECT count(*) FROM talk_people WHERE chat=m.chat)=2 AS direct,
        EXISTS (SELECT 1 FROM talk_woken w WHERE w.recipient=d.recipient AND w.message=d.message) AS sent
        FROM talk_delivery d JOIN talk_messages m ON m.id=d.message
        WHERE d.recipient=?"""
    rows = conn.execute(query + " ORDER BY m.id LIMIT 10", (who,)).fetchall()
    if len(rows) == 10:
        # Woken but uncleared messages must not hide newer ones from the runner, nor bot messages the owner's.
        unwoken = """ AND m.id>? AND NOT EXISTS (SELECT 1 FROM talk_woken w
            WHERE w.recipient=d.recipient AND w.message=d.message)"""
        last = rows[-1]["id"]
        more = {r["id"]: r for r in conn.execute(query + unwoken + " AND m.from_owner=1 ORDER BY m.id LIMIT 10", (who, last))}
        if any(r["sent"] for r in rows):
            more.update({r["id"]: r for r in conn.execute(query + unwoken + " ORDER BY m.id LIMIT 10", (who, last))})
        rows += [more[i] for i in sorted(more)]
    out = []
    for r in rows:
        item = dict(r)
        item["from_owner"] = bool(item["from_owner"])
        if item.pop("sent"):
            item["sent"] = True
        out.append(item)
    return out


CLAIM_LEASE_S = 300  # an active claim older than this belongs to an attempt that died without finishing


def claim_delivery(conn, who, mid) -> dict | None:
    """Claim MID for one delivery attempt by WHO before its body is exposed.

    Returns {"claim": token, "exposed": bool}, or None while another attempt holds an active lease.
    Exposure is sticky: a later attempt gets a new token but exposed stays set, so withdrawal stays refused.
    """
    import secrets
    import time

    row = conn.execute(
        "SELECT token, exposed, claimed_at, active FROM talk_delivery_claims WHERE recipient=? AND message=?",
        (who, mid),
    ).fetchone()
    if row is not None and row["active"] and time.time() - row["claimed_at"] < CLAIM_LEASE_S:
        return None
    token = secrets.token_hex(16)
    if row is None:
        conn.execute(
            """INSERT INTO talk_delivery_claims(recipient,message,token,exposed,claimed_at,active)
               SELECT recipient,message,?,0,?,1 FROM talk_delivery WHERE recipient=? AND message=?""",
            (token, time.time(), who, mid),
        )
        exposed = False
    else:  # finished attempt, or one that died: take over with a new token, keeping exposure history
        conn.execute(
            "UPDATE talk_delivery_claims SET token=?, claimed_at=?, active=1 WHERE recipient=? AND message=?",
            (token, time.time(), who, mid),
        )
        exposed = bool(row["exposed"])
    if not conn.execute(
        "SELECT 1 FROM talk_delivery_claims WHERE recipient=? AND message=? AND token=?", (who, mid, token)
    ).fetchone():
        return None
    return {"claim": token, "exposed": exposed}


def expose_delivery(conn, who, mid, token) -> bool:
    """Verify this attempt still owns MID's active claim and record possible exposure, before any body is typed.

    Returns False when ownership was lost (taken over or released); the caller must not type then.
    """
    if not token:
        return False
    return conn.execute(
        "UPDATE talk_delivery_claims SET exposed=1 WHERE recipient=? AND message=? AND token=? AND active=1",
        (who, mid, token),
    ).rowcount == 1


def release_delivery(conn, who, mid, token) -> None:
    """End this attempt's own lease: drop it while never exposed, otherwise keep the sticky exposed claim inactive."""
    if not token:
        return
    conn.execute(
        "DELETE FROM talk_delivery_claims WHERE recipient=? AND message=? AND token=? AND exposed=0",
        (who, mid, token),
    )
    conn.execute(
        "UPDATE talk_delivery_claims SET active=0 WHERE recipient=? AND message=? AND token=?",
        (who, mid, token),
    )


def mark_sent(conn, who, mid):
    """A lookup line for MID was typed. The delivery stays open until the bot clears it."""
    conn.execute("DELETE FROM talk_delivery_claims WHERE recipient=? AND message=?", (who, mid))
    conn.execute("""DELETE FROM talk_woken WHERE NOT EXISTS (SELECT 1 FROM talk_delivery d
        WHERE d.recipient=talk_woken.recipient AND d.message=talk_woken.message)""")
    conn.execute("INSERT OR IGNORE INTO talk_woken SELECT recipient,message FROM talk_delivery WHERE recipient=? AND message=?",
                 (who, mid))


def was_sent(conn, who, mid) -> bool:
    return conn.execute("SELECT 1 FROM talk_woken WHERE recipient=? AND message=?", (who, mid)).fetchone() is not None


def received(conn, who, mid):
    conn.execute("DELETE FROM talk_delivery_claims WHERE recipient=? AND message=?", (who, mid))
    conn.execute("DELETE FROM talk_woken WHERE recipient=? AND message=?", (who, mid))
    if not clear_delivery(conn, "d.recipient=? AND d.message=?", (who, mid)):
        return
    msg = conn.execute("SELECT * FROM talk_messages WHERE id=?", (mid,)).fetchone()
    if msg["board_id"]:
        conn.execute("DELETE FROM board_answers WHERE recipient=? AND post_id=?", (who, msg["board_id"]))
        conn.execute("INSERT OR IGNORE INTO talk_board_seen VALUES(?,?)", (who, msg["board_id"]))
    if not msg["target"] or msg["target"].startswith("file:"):
        return
    if msg["mail_id"] and msg["seq"] == 0:
        conn.execute("UPDATE channel_messages SET accepted=1 WHERE target=? AND id=?", (who, msg["mail_id"]))
    if msg["mail_id"] and msg["seq"]:
        conn.execute("""INSERT INTO channel_reads VALUES(?,?,?,?) ON CONFLICT(target,id,reader)
            DO UPDATE SET seq=max(seq,excluded.seq)""", (msg["target"], msg["mail_id"], who, msg["seq"]))


def _recorded_memory(project, item, chat):
    row = item if chat else project
    return row["memory"]


def _created_recorded_memory(project, item, chat):
    row = item if chat else project
    return bool(row["memory_created"])


def _can_write_project_memory(conn, who, project, item, existing, memory_name, *, chat=None, has_memory_write=False):
    """Without memory:write, create a new memory or update only the one this project created."""
    if has_memory_write or existing is None:
        return True
    return (_recorded_memory(project, item, chat) == memory_name
            and _created_recorded_memory(project, item, chat))


def has_saved_memory(conn, name):
    return bool(name and conn.execute(
        "SELECT 1 FROM handoffs WHERE name=? AND trim(summary)!=''", (name,)
    ).fetchone())


def archive_finished_work(conn, pid, who, memory, *, chat=None):
    """Archive chats and release claims in the same transaction as closing the project."""
    stamp = iso(now())
    if chat is None:
        conn.execute("UPDATE talk_projects SET finished=?,finished_by=? WHERE id=?", (stamp, who, pid))
    closing = f"Finished by @{who}."
    if memory:
        closing += f" (memory: {memory})"
    conn.execute(
        """UPDATE talk_chats SET archived=?,memory=coalesce(?,memory),closing=coalesce(closing,?)
        WHERE project=? AND (? IS NULL OR id=?) AND archived IS NULL""",
        (stamp, memory, closing[:ARCHIVE_CLOSING_MAX], pid, chat, chat),
    )
    in_work = ("SELECT m.id FROM talk_messages m JOIN talk_chats c ON c.id=m.chat "
               "WHERE c.project=? AND (? IS NULL OR c.id=?)")
    for table in ("talk_delivery_claims", "talk_woken", "talk_delivery"):
        conn.execute(f"DELETE FROM {table} WHERE message IN ({in_work})", (pid, chat, chat))
    conn.execute("""DELETE FROM active_work WHERE id IN
        (SELECT work FROM talk_work WHERE project=? AND (? IS NULL OR chat=?))""", (pid, chat, chat))


def finish(conn, who, pid, chat, memory, *, summary=None, history=None,
           title=None, revision=None, state=None, has_memory_write=False):
    from homebase import handoffs

    project = conn.execute("SELECT * FROM talk_projects WHERE id=?", (pid,)).fetchone()
    require(project and who in members(conn, pid), "Project membership required.")
    require(bool(chat) == (pid == 1), "Finish a whole project or just one Small changes chat.")
    item = conn.execute("SELECT * FROM talk_chats WHERE id=? AND project=1 AND archived IS NULL",
                        (chat,)).fetchone() if chat else project
    require(item and who in (item["lead"], project["lead"]), "Only the lead can finish this work.")
    from homebase import jobs
    require(chat or project["finished"] is not None or not jobs.is_job(conn, project["thread"]),
            "This project runs as a job: use finish_step. It closes when its board post is marked done.")
    already_finished = project["finished"] is not None
    require(not already_finished or not has_saved_memory(conn, project["memory"]), "Project already finished.")

    saved = None
    if summary is not None or history is not None:
        handoffs.check_name(memory)
        store = handoffs.HandoffStore(None)  # uses caller's open transaction conn via save_in_tx
        existing = store._row(conn, memory)
        require(
            _can_write_project_memory(conn, who, project, item, existing, memory,
                                      chat=chat, has_memory_write=has_memory_write),
            f"Cannot overwrite existing memory {memory} without memory:write; use a new memory name or the one this project created.",
        )
        if revision is not None:
            save_rev = revision
        elif existing is None:
            save_rev = 0
        else:
            save_rev = None
        if title is not None:
            save_title = title
        elif existing is None:
            raw_title = (item["title"] if chat else project["name"]) or memory
            save_title = " ".join(str(raw_title).split())[:handoffs.MAX_TITLE]
        else:
            save_title = None
        if state is not None:
            save_state = state
        elif not chat or existing is None:
            save_state = "closed"
        else:
            save_state = None
        saved = store.save_in_tx(
            conn, memory, who,
            revision=save_rev,
            summary=summary,
            append=history,
            title=save_title,
            state=save_state,
        )
        created_here = 1 if existing is None or (
            _recorded_memory(project, item, chat) == memory and _created_recorded_memory(project, item, chat)
        ) else 0
        if chat:
            conn.execute("UPDATE talk_chats SET memory=?,memory_created=? WHERE id=?",
                         (memory, created_here, chat))
        else:
            conn.execute("UPDATE talk_projects SET memory=?,memory_created=? WHERE id=?",
                         (memory, created_here, pid))
    else:
        recorded = _recorded_memory(project, item, chat)
        require(recorded and memory == recorded,
                "Finish without a summary only for this project's recorded memory.")
    require(has_saved_memory(conn, memory),
            "Save the project memory first, or pass summary (and optional history) to finish_project.")

    prefix = f"Saved memory {saved['name']} (rev {saved['revision']}). " if saved else ""
    if already_finished:
        return prefix + "Project memory recorded."
    archive_finished_work(conn, pid, who, memory, chat=chat)
    return prefix + ("Archived. The lead can close the project board thread." if not chat else "Chat archived.")


def _archive_blockers(conn, chat: int, notifier=None, *, for_hourly: bool = False, owner_answered: bool = False):
    """Return (plain reason why chat cannot be archived yet or None, open asks).

    The open asks are every unanswered ask between bots. They do not block archive_chat once read:
    the one who closes says how it ended. The hourly job waits 3 quiet days and names them.
    A bot's @owner mention blocks until the owner writes there, unless the lead passes owner_answered.
    owner_answered also lets the lead close over read owner messages that ask no question.
    """
    from homebase import board

    lead_asks = []

    drop_owner_deliveries(conn)
    undeliv = conn.execute(
        "SELECT d.recipient FROM talk_delivery d JOIN talk_messages m ON m.id=d.message WHERE m.chat=? LIMIT 1",
        (chat,),
    ).fetchone()
    if undeliv:
        return f"Cannot archive while a message to @{undeliv[0]} is still undelivered.", lead_asks

    claim = conn.execute(
        "SELECT w.work FROM talk_work w JOIN active_work a ON a.id=w.work WHERE w.chat=? LIMIT 1",
        (chat,),
    ).fetchone()
    if claim:
        return f"Cannot archive while active work claim #{claim[0]} belongs to this chat.", lead_asks

    chat_bots = {b for b in people(conn, chat) if b != board.OWNER}
    if chat_bots and conn.execute("SELECT 1 FROM sqlite_master WHERE name='approvals'").fetchone():
        handles = {
            r[0]: r[1]
            for r in conn.execute("SELECT profile, handle FROM bot_profiles")
            if r[0] in chat_bots
        }
        names = chat_bots | set(handles.values())
        if names:
            placeholders = ",".join("?" for _ in names)
            app_row = conn.execute(
                f"SELECT requester FROM approvals WHERE status='pending' AND requester IN ({placeholders}) LIMIT 1",
                tuple(sorted(names)),
            ).fetchone()
            if app_row:
                return f"Cannot archive while an open approval request from {app_row[0]} is pending.", lead_asks

    msgs = conn.execute(
        "SELECT id, author, body, from_owner, parent FROM talk_messages WHERE chat=? AND withdrawn_at IS NULL ORDER BY id ASC",
        (chat,),
    ).fetchall()

    by_bot = {}
    for m in msgs:
        if not m["from_owner"] and m["author"] != board.OWNER:
            by_bot.setdefault(m["author"], []).append(m)

    def answered(bot, mid):
        """BOT replied to MID itself, or wrote later without replying to another message."""
        return any(r["id"] > mid and r["parent"] in (mid, None) for r in by_bot.get(bot, ()))

    owner_ids = {m["id"] for m in msgs if m["from_owner"] or m["author"] == board.OWNER}

    def owner_answered_by(bot, mid):
        """A reply to this or a later owner message also answers the earlier ones."""
        return answered(bot, mid) or any(r["id"] > mid and r["parent"] in owner_ids and r["parent"] > mid
                                         for r in by_bot.get(bot, ()))

    last_owner_id = 0
    for m in msgs:
        if m["id"] in owner_ids:
            last_owner_id = m["id"]
            targets = {r[0] for r in conn.execute("SELECT recipient FROM talk_owner_targets WHERE message=?", (m["id"],))}
            if any(owner_answered_by(b, m["id"]) for b in (targets or chat_bots)):
                continue
            if "?" in (m["body"] or ""):
                return f"Cannot archive while message #{m['id']} from {board.OWNER} has no answer.", lead_asks
            if owner_answered and not for_hourly:
                continue
            hint = "" if for_hourly else (" If it needs no answer, the lead can pass owner_answered=true and say in the "
                                          "closing line how it ended.")
            return f"Cannot archive while message #{m['id']} from {board.OWNER} has no answer.{hint}", lead_asks

    if not owner_answered:
        for m in msgs:
            if m["id"] <= last_owner_id or m["from_owner"] or m["author"] == board.OWNER:
                continue
            mentioned = mentions.parse_mentions(m["body"])
            if any(is_owner_impersonation(name, board.OWNER) for name in mentioned):
                return (f"Cannot archive while @{board.OWNER} has an unanswered mention in message #{m['id']}. "
                        "If the owner answered elsewhere, the lead can pass owner_answered=true and say in the closing line what he answered."), lead_asks

    asks = []
    for m in msgs:
        if m["from_owner"] or m["author"] == board.OWNER:
            continue
        mentioned_bots = set()
        for name in mentions.parse_mentions(m["body"]):
            if name.casefold() == "everyone":
                mentioned_bots.update(chat_bots - {m["author"]})
            elif not is_owner_impersonation(name, board.OWNER):
                bot = resolve_known_bot(conn, name, notifier)
                if bot and bot in chat_bots and bot != m["author"]:
                    mentioned_bots.add(bot)
        if len(chat_bots) == 2 and m["author"] in chat_bots and "?" in (m["body"] or ""):
            mentioned_bots.add(next(b for b in chat_bots if b != m["author"]))
        for target in sorted(mentioned_bots):
            if not answered(target, m["id"]):
                asks.append({"author": m["author"], "target": target, "id": m["id"]})
    return None, asks


def archive_chat(conn, who, chat: int, closing: str, *, notifier=None, owner_answered: bool = False):
    """Archive a finished Small changes or single project chat with a <=240-char closing line."""
    require(isinstance(closing, str) and closing.strip(), "Provide a closing line.")
    clean = " ".join(closing.split())
    require(len(clean) <= ARCHIVE_CLOSING_MAX, f"Closing line is at most {ARCHIVE_CLOSING_MAX} characters.")
    require(not find_secret(clean), "Provide a closing line without credentials.")
    if isinstance(owner_answered, str):
        owner_answered = owner_answered.strip().lower() in ("1", "true", "yes")
    owner_answered = owner_answered is True
    row = conn.execute(
        "SELECT c.*, p.lead AS project_lead FROM talk_chats c JOIN talk_projects p ON p.id=c.project WHERE c.id=?",
        (chat,),
    ).fetchone()
    require(row, "Unknown chat.")
    require(row["archived"] is None, "Chat is already archived.")
    require(who in (row["lead"], row["project_lead"]), "Only the chat opener or project lead can archive this chat.")
    blocker, _lead_asks = _archive_blockers(conn, chat, notifier=notifier, owner_answered=owner_answered)
    if blocker:
        raise ValueError(blocker)
    stamp = iso(now())
    conn.execute("UPDATE talk_chats SET archived=?, closing=? WHERE id=?", (stamp, clean, chat))
    return {"chat": chat, "archived": stamp, "closing": clean}


OWNER_ARCHIVE_CLOSING = "Archived by the owner."


def owner_archive_chat(conn, chat: int):
    """The hub owner archives any open chat from Bot talk: no opener/lead rule and no blockers.

    Pending deliveries (and their typed-alert marks) for the chat are cleared so no bot is woken for it.
    Archiving an already archived chat changes nothing.
    """
    row = conn.execute("SELECT id, archived, closing FROM talk_chats WHERE id=?", (chat,)).fetchone()
    if row is None:
        raise LookupError("No such chat.")
    if row["archived"] is not None:
        return {"chat": chat, "archived": row["archived"], "closing": row["closing"], "already": True}
    conn.execute("DELETE FROM talk_woken WHERE message IN (SELECT id FROM talk_messages WHERE chat=?)", (chat,))
    conn.execute("DELETE FROM talk_delivery WHERE message IN (SELECT id FROM talk_messages WHERE chat=?)", (chat,))
    stamp = iso(now())
    conn.execute("UPDATE talk_chats SET archived=?, closing=? WHERE id=? AND archived IS NULL",
                 (stamp, OWNER_ARCHIVE_CLOSING, chat))
    return {"chat": chat, "archived": stamp, "closing": OWNER_ARCHIVE_CLOSING, "already": False}


def owner_delete_chat(conn, chat: int):
    """The hub owner permanently deletes a chat (open or archived) and everything that belongs to it."""
    row = conn.execute("SELECT id FROM talk_chats WHERE id=?", (chat,)).fetchone()
    if row is None:
        raise LookupError("No such chat.")
    in_chat = "SELECT id FROM talk_messages WHERE chat=?"
    for table in ("talk_delivery", "talk_woken", "talk_owner_targets", "talk_reads"):
        conn.execute(f"DELETE FROM {table} WHERE message IN ({in_chat})", (chat,))
    # Replies point at their parent; clear those links before the messages go.
    conn.execute(f"UPDATE talk_messages SET parent=NULL WHERE parent IN ({in_chat})", (chat,))
    removed = conn.execute("DELETE FROM talk_messages WHERE chat=?", (chat,)).rowcount
    conn.execute("DELETE FROM talk_people WHERE chat=?", (chat,))
    # An active work claim stays; it just no longer names this chat.
    conn.execute("UPDATE talk_work SET chat=NULL WHERE chat=?", (chat,))
    conn.execute("DELETE FROM talk_chats WHERE id=?", (chat,))
    return {"chat": chat, "deleted": True, "messages": removed}


def archive_quiet_chats(db, *, now_dt: datetime | None = None, quiet_hours: int = QUIET_ARCHIVE_HOURS, notifier=None) -> list[int]:
    """Hourly backstop: archive open chats with >=1 message, quiet >= quiet_hours, and no open blockers.

    When the only open things are unanswered asks between bots, wait 3 quiet days and name them.
    Never treats an @owner mention as answered.
    """
    current = now_dt or now()
    archived_ids = []
    with db.transaction() as conn:
        rows = conn.execute(
            """SELECT c.id, max(m.created) AS latest, count(m.id) AS cnt
               FROM talk_chats c LEFT JOIN talk_messages m ON m.chat=c.id
               WHERE c.archived IS NULL AND c.archive_pending=0
                 AND NOT EXISTS (SELECT 1 FROM job_projects j WHERE j.project_id=c.project AND j.state!='done')
               GROUP BY c.id"""
        ).fetchall()
        for r in rows:
            if not r["cnt"] or not r["latest"]:
                continue
            try:
                latest_dt = datetime.fromisoformat(str(r["latest"]).replace("Z", "+00:00"))
                if latest_dt.tzinfo is None:
                    continue
            except (TypeError, ValueError):
                continue
            age = current - latest_dt
            if age < timedelta(hours=quiet_hours):
                continue
            blocker, open_asks = _archive_blockers(conn, r["id"], notifier=notifier, for_hourly=True)
            closing = QUIET_ARCHIVE_CLOSING
            if blocker is not None:
                continue
            if open_asks:
                if age < timedelta(days=3):
                    continue
                names = ", ".join(f"@{a['target']} in message #{a['id']}" for a in open_asks)
                closing = f"Archived by itself after 3 quiet days. Still open: {names}."[:ARCHIVE_CLOSING_MAX]
            conn.execute(
                "UPDATE talk_chats SET archived=?, closing=? WHERE id=? AND archived IS NULL",
                (iso(current), closing, r["id"]),
            )
            archived_ids.append(r["id"])
    return archived_ids


def notify(ctx, mid):
    """The webhook is a hint. Delivery and read state live in the inbox."""
    _notify_parts(ctx.board.db, ctx.board, ctx.cfg, mid)


def notify_app(app, mid):
    """Notify recipients of message mid from an aiohttp web handler."""
    from homebase.server import BOARD, CFG, DB
    _notify_parts(app[DB], app[BOARD], app.get(CFG), mid)


def _notify_parts(db, board_store, cfg, mid):
    from homebase.bot_handoffs import BotHandoffStore, HandoffConfig
    notifier = board_store.mentions
    if not notifier:
        return
    holds = BotHandoffStore(db, HandoffConfig.load_safe(cfg.handoff_config_file if cfg else None))
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM talk_messages WHERE id=?", (mid,)).fetchone()
        owners = owner_recipients(conn)
        dest = [r[0] for r in conn.execute("SELECT recipient FROM talk_delivery WHERE message=?", (mid,)) if r[0] not in owners]
        handles = board_store._handles(conn)
    names = [handles.get(b, b) for b in dest if not holds.is_held(b)]
    if names:
        notifier.notify_chat(mid, row["chat"], row["author"], names, from_owner=bool(row["from_owner"]))


def masked(text):
    import re
    from homebase.secret_scan import PATTERNS
    if not isinstance(text, str):
        return text
    for _, pattern in PATTERNS:
        text = pattern.sub("[masked]", text)
    return re.sub(r"(?i)\b(?:authorization|bearer|password|token|secret|api[_-]?key)\b[\s:=]+(?:bearer\s+)?[^\s,;]+",
                  "[masked]", text)


def _snippet(text, limit=140):
    if not text:
        return ""
    clean = " ".join(masked(text).split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def _add_read_marks(conn, messages) -> None:
    """Give each message its readers, and those it was sent to who haven't picked it up, with one query."""
    from homebase import board
    by_id = {m["id"]: m for m in messages}
    for message in messages:
        message["read_by"], message["unread"] = [], []
    if not by_id:
        return
    ids = ",".join("?" * len(by_id))
    rows = conn.execute(f"""SELECT x.message,x.who,x.seen FROM (
            SELECT message,reader AS who,1 AS seen FROM talk_reads WHERE message IN ({ids})
            UNION ALL SELECT d.message,d.recipient,0 FROM talk_delivery d WHERE d.message IN ({ids})
              AND NOT EXISTS (SELECT 1 FROM talk_reads r WHERE r.message=d.message AND r.reader=d.recipient)
        ) x JOIN talk_messages m ON m.id=x.message
        WHERE x.who=? OR EXISTS (SELECT 1 FROM talk_people p WHERE p.chat=m.chat AND p.bot=x.who)
        ORDER BY x.message,x.who""", (*by_id, *by_id, board.OWNER))
    for row in rows:
        by_id[row["message"]]["read_by" if row["seen"] else "unread"].append(masked(row["who"]))


def owner_view(db, chat=None, before=None, query="", archived=None):
    """Read-only owner projection. Never invoke this from a bot tool or advance receipts."""
    from homebase import board

    def safe(row):
        return {key: masked(value) for key, value in dict(row).items()}

    with db.connect() as conn:
        handles = {
            masked(r[0]): masked(r[1])
            for r in conn.execute("SELECT profile, handle FROM bot_profiles")
        }
        projects = [safe(r) for r in conn.execute("""SELECT id,name,lead,
            CASE WHEN thread > 0 THEN thread END AS thread,finished,finished_by,memory,
            (SELECT group_concat(bot,', ') FROM talk_members WHERE project=talk_projects.id) AS bots
            FROM talk_projects
            WHERE id > 1 OR EXISTS (SELECT 1 FROM talk_chats c WHERE c.project=talk_projects.id)
            ORDER BY finished IS NOT NULL,id DESC""")]
        chats = []
        for r in conn.execute("""SELECT c.id,c.project,c.title,c.lead,c.archived,c.memory,c.closing,c.origin_project,
            (SELECT name FROM talk_projects op WHERE op.id=c.origin_project) AS origin_project_name,
            (SELECT group_concat(bot,', ') FROM talk_people WHERE chat=c.id) AS participants,
            count(m.id) AS total,max(m.id) AS latest,
            (SELECT created FROM talk_messages lm WHERE lm.chat=c.id ORDER BY lm.id DESC LIMIT 1) AS latest_at,
            (SELECT author FROM talk_messages lm WHERE lm.chat=c.id ORDER BY lm.id DESC LIMIT 1) AS last_author,
            (SELECT body FROM talk_messages lm WHERE lm.chat=c.id ORDER BY lm.id DESC LIMIT 1) AS last_body
            FROM talk_chats c
            LEFT JOIN talk_messages m ON c.id=m.chat GROUP BY c.id ORDER BY latest DESC"""):
            item = safe(r)
            item["last_preview"] = _snippet(r["last_body"], 120)
            item.pop("last_body", None)
            chats.append(item)
        messages = []
        if chat or query:
            rows = conn.execute("""SELECT m.id,m.chat,m.author,m.created,m.body,m.parent,
                m.board_id,m.mail_id,m.detail,m.from_owner,m.withdrawn_at,m.withdrawn_by,
                p.author AS parent_author, p.body AS parent_body
                FROM talk_messages m
                LEFT JOIN talk_messages p ON p.id=m.parent
                JOIN talk_chats tc ON tc.id=m.chat
                WHERE (? IS NULL OR m.chat=?) AND (? IS NULL OR m.id<?)
                  AND (? IS NULL OR (tc.archived IS NOT NULL) = ?)
                ORDER BY m.id DESC""", (chat, chat, before, before, archived, archived))
            for row in rows:
                item = safe(row)
                item["from_owner"] = bool(row["from_owner"])
                if row["withdrawn_at"]:
                    item["withdrawn"] = True
                    item["original_body"] = item["body"]
                    item["body"] = withdrawn_line(row["withdrawn_by"])
                    if item.get("detail"):
                        item["original_detail"] = item["detail"]
                    item["detail"] = None
                else:
                    item.pop("withdrawn_at", None)
                    item.pop("withdrawn_by", None)
                item["parent_preview"] = _snippet(row["parent_body"], 140) if row["parent"] is not None else ""
                item.pop("parent_body", None)
                if query:
                    qlow = query.casefold()
                    chat_meta = next((c for c in chats if c["id"] == item["chat"]), None)
                    hay = (item["body"] + " " + (item["detail"] or "") + " " +
                           ((chat_meta.get("title") or "") + " " + (chat_meta.get("closing") or "") if chat_meta else "")).casefold()
                    if qlow not in hay:
                        continue
                messages.append(item)
                if len(messages) == 31:
                    break
        _add_read_marks(conn, messages[:30])
        for item in messages[:30]:
            own = bool(item.get("from_owner"))
            item["can_withdraw"] = bool(
                own and not item.get("withdrawn") and not item.get("board_id") and item.get("unread")
            )
        known_bots = []
        seen_bots = set()
        for r in conn.execute("SELECT profile, handle, adapter FROM bot_profiles ORDER BY handle"):
            if is_owner_impersonation(r["profile"]) or is_owner_impersonation(r["handle"]):
                continue
            seen_bots.add(r["profile"])
            known_bots.append({"profile": r["profile"], "handle": r["handle"], "remote": r["adapter"] == "remote"})
        for r in conn.execute("SELECT name FROM mcp_agents WHERE instr(scope,'board:')>0 OR scope='all' ORDER BY name"):
            if r["name"] in seen_bots or is_owner_impersonation(r["name"]):
                continue
            seen_bots.add(r["name"])
            known_bots.append({"profile": r["name"], "handle": handles.get(r["name"], r["name"]), "remote": True})
        return dict(
            owner=board.OWNER,
            handles=handles,
            known_bots=known_bots,
            projects=projects,
            chats=chats,
            messages=messages[:30],
            more=len(messages) > 30,
        )


def _waiting_words(note: str):
    """Map a delivery note to its own short reason, or None when the note is not a wait."""
    low = (note or "").lower()
    if not low:
        return None
    if "waiting for the text in its box" in low or "composer already has text" in low:
        return "waiting for the text in its box"
    if "sitting in the box" in low or "needs enter" in low or "typed in input box" in low:
        return "message is sitting in the box and needs Enter"
    if "recent key" in low:
        return "recent key in its terminal"
    if "screen is open" in low or "attached" in low:
        return "screen open"
    if "composer not found" in low or "input box" in low:
        return "can't find its input box"
    if "permission" in low or "trust" in low or "sign-in" in low or "needs owner" in low or "question" in low:
        return "asks something on its screen"
    if "not running" in low or "not found" in low or "unavailable" in low:
        return "not running"
    if "hold" in low:
        return "on hold"
    return None


def _webhook_allow(app) -> set[str]:
    from homebase.server import BOARD
    board_store = app.get(BOARD)
    notifier = getattr(board_store, "mentions", None)
    if notifier is None or not getattr(notifier, "enabled", True):
        return set()
    return {str(a).casefold() for a in (getattr(notifier, "allow", ()) or ())}


def owner_delivery_status(app, chat: int, handles: dict | None = None) -> dict | None:
    """Quiet per-bot delivery status for the newest owner message in chat."""
    from homebase.bot_handoffs import BotHandoffStore, HandoffConfig
    from homebase.bots_web import BOT_CONTROLLERS, SETUP, _find_controller
    from homebase.server import CFG, DB

    db = app[DB]
    cfg = app.get(CFG)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT id FROM talk_messages WHERE chat=? AND from_owner=1 ORDER BY id DESC LIMIT 1",
            (chat,),
        ).fetchone()
        if not row:
            return None
        mid = row[0]
        targets = [r[0] for r in conn.execute("SELECT recipient FROM talk_owner_targets WHERE message=? ORDER BY recipient", (mid,))]
        if not targets:
            return {"message": mid, "bots": []}
        pending_set = {r[0] for r in conn.execute("SELECT recipient FROM talk_delivery WHERE message=?", (mid,))}
        sent_set = {r[0] for r in conn.execute("SELECT recipient FROM talk_woken WHERE message=?", (mid,))}
        profiles = {r["profile"]: dict(r) for r in conn.execute("SELECT profile, handle, adapter, mode FROM bot_profiles")}
        hmap = handles if handles is not None else {k: v["handle"] for k, v in profiles.items()}
    items = []
    if all(bot not in pending_set for bot in targets):
        for bot in targets:
            handle = hmap.get(bot, bot)
            items.append({"bot": bot, "handle": handle, "state": "read", "label": "read"})
        return {"message": mid, "bots": items}

    holds = BotHandoffStore(db, HandoffConfig.load_safe(cfg.handoff_config_file if cfg else None))
    allow = _webhook_allow(app)
    ctrls = app.get(BOT_CONTROLLERS, ())
    setup = app.get(SETUP)
    ctrl_info = {}
    for ctrl in ctrls:
        try:
            for b in ctrl.list_bots({}):
                ctrl_info[b.get("handle", "")] = b
                if b.get("profile"):
                    ctrl_info[b["profile"]] = b
        except Exception:
            pass

    def waiting(bot, handle, reason):
        label = reason if reason.startswith("waiting ") else "waiting: " + reason
        return {"bot": bot, "handle": handle, "state": "waiting", "reason": reason, "label": label}

    for bot in targets:
        handle = hmap.get(bot, bot)
        if bot not in pending_set:
            items.append({"bot": bot, "handle": handle, "state": "read", "label": "read"})
            continue
        if bot in sent_set:
            items.append({"bot": bot, "handle": handle, "state": "sent", "label": "sent"})
            continue
        prof = profiles.get(bot)
        is_remote = (prof is None) or (prof.get("adapter") == "remote") or (bot == "claude-ai")
        woken_by_webhook = bot.casefold() in allow or str(handle).casefold() in allow
        if is_remote and not woken_by_webhook:
            items.append({"bot": bot, "handle": handle, "state": "next_check", "label": "sees it at its next check"})
            continue
        if is_remote and woken_by_webhook:
            items.append({"bot": bot, "handle": handle, "state": "sent", "label": "sent"})
            continue
        if holds.is_held(bot) or holds.is_held(handle):
            items.append(waiting(bot, handle, "on hold"))
            continue
        binfo = ctrl_info.get(handle) or ctrl_info.get(bot)
        if binfo is not None:
            if binfo.get("disconnected") or binfo.get("state") != "active":
                items.append(waiting(bot, handle, "not running"))
                continue
            ctrl = _find_controller(app, handle)
            note = ""
            if ctrl is not None and hasattr(ctrl, "delivery_note"):
                try:
                    note = str(ctrl.delivery_note(handle) or "")
                except Exception:
                    note = ""
            reason = _waiting_words(note)
            if reason:
                items.append(waiting(bot, handle, reason))
                continue
            items.append({"bot": bot, "handle": handle, "state": "sent", "label": "sent"})
            continue
        if setup is not None and prof is not None:
            try:
                prog = setup.progress(prof) or {}
                if (prog.get("steps") or {}).get("start") != "done":
                    items.append(waiting(bot, handle, "not running"))
                    continue
                reason = _waiting_words(str(prog.get("wake_note") or ""))
                if reason:
                    items.append(waiting(bot, handle, reason))
                    continue
            except Exception:
                pass
        items.append({"bot": bot, "handle": handle, "state": "sent", "label": "sent"})
    return {"message": mid, "bots": items}
