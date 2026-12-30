"""Project chat tools. A bot may only read its own conversations."""
from __future__ import annotations

import json

from homebase import board, talk
from homebase.api_tokens import MEMORY_WRITE, agent_name, effective_scopes
from homebase.bot_handoffs import BotHandoffStore, HandoffConfig
from homebase.mcp_tools import GENERAL, McpTool
from homebase.mcp_tools.jobs import STEPS_SCHEMA, QUICK_SCHEMA, TWO_SCHEMA, WAIT_SCHEMA
from homebase.talk import require


def _summary_meta(info, who, chat):
    """Add compact summary hints for the chat opener (or project lead when required)."""
    if not info:
        return {}
    out = {}
    state = info["state"]
    if state in ("due", "required"):
        out["summary_by"] = info["opener"]
        out["summary_through_target"] = info["latest_id"]
        if who == info["opener"] or (state == "required" and who == info["project_lead"]):
            out["summary_note"] = (
                f"Summary {state}: call summarize_chat(chat={chat}, message={info['latest_id']}, text=...) "
                "(at most 1,200 characters)."
            )
    return out


def _thread_project(conn, thread):
    row = conn.execute("""SELECT p.id FROM talk_projects p JOIN board_posts b ON b.id=p.thread
        WHERE p.thread=? AND p.id>1 AND p.finished IS NULL AND b.status='open' AND b.audience='board'""",
                       (thread,)).fetchone()
    require(row, f"No open project for board thread #{thread}.")
    return row[0]


def _route_project(conn, who, args, team):
    """Every new bot chat names its open project or that project's board thread."""
    return talk.resolve_open_project(
        conn, who, team, pid=args.get("project"), thread=args.get("thread"), by="project or thread"
    )


def _send(conn, who, args, notifier):
    body = args.get("text")
    require(isinstance(body, str) and body.strip(), "Message required.")
    board._post_text("", body)
    board.check_agent_limits(body, label="Chat messages", limit=board.CHAT_MAX_BODY_CHARS)
    board.check_detail(args.get("detail"))
    request = talk.label(args.get("request_id"))
    chat = args.get("chat")
    old = conn.execute("SELECT * FROM talk_messages WHERE author=? AND request=?", (who, request)).fetchone()
    if old:
        if not chat:
            bots = args.get("bots")
            require(isinstance(bots, list), "Name the bots in the new chat.")
            original = conn.execute("SELECT project,title FROM talk_chats WHERE id=?", (old["chat"],)).fetchone()
            same_project = (("project" not in args or args["project"] == original["project"]) and
                            ("thread" not in args or _thread_project(conn, args["thread"]) == original["project"]))
            require(same_project and
                    talk.label(args.get("title", "Direct message")) == original["title"] and
                    {talk.profile(conn, b, notifier) for b in bots} | {who} == talk.people(conn, old["chat"]),
                    "Request ID in use.")
        require(old["body"] == body and (chat is None or chat == old["chat"]) and
                old["parent"] == args.get("reply_to") and old["detail"] == args.get("detail"), "Request ID in use.")
        info = talk.summary_info(conn, old["chat"])
        out = {"chat": old["chat"], "message": old["id"], "summary": info["state"]}
        out.update(_summary_meta(info, who, old["chat"]))
        return out
    if not chat:
        bots = args.get("bots")
        require(isinstance(bots, list), "Name the bots in the new chat.")
        team = {talk.profile(conn, b, notifier) for b in bots} | {who}
        require(len(team) > 1, "Choose at least one other bot.")
        pid = _route_project(conn, who, args, team)
        chat = talk.open_chat(conn, pid, who, team, args.get("title", "Direct message"))
    mid = talk.send(conn, chat, who, body, parent=args.get("reply_to"), detail=args.get("detail"), request=request, notifier=notifier)
    info = talk.summary_info(conn, chat)
    out = {"chat": chat, "message": mid, "summary": info["state"], "_new": True}
    out.update(_summary_meta(info, who, chat))
    return out


def _read(conn, who, args):
    chat = args.get("chat")
    explicit_after = "after" in args
    after = args.get("after", 0)
    query = args.get("query", "")
    require(isinstance(query, str) and len(query) <= 200, "Use a short search phrase.")
    if not chat and not query and not args.get("message"):
        rows = conn.execute("""SELECT p.id,p.name,p.lead,p.thread,p.finished,c.id chat,c.title,c.archived
            FROM talk_projects p JOIN talk_members t ON p.id=t.project
            LEFT JOIN talk_chats c ON c.project=p.id AND c.id IN (SELECT chat FROM talk_people WHERE bot=?)
            WHERE t.bot=? AND (p.id > 1 OR c.id IS NOT NULL)
            AND (? OR (p.finished IS NULL AND c.archived IS NULL))
            ORDER BY p.id,c.id LIMIT 20 OFFSET ?""", (who, who, args.get("archived") is True, after))
        projects = []
        for r in rows:
            item = dict(r)
            if projects and len(json.dumps(projects+[item], ensure_ascii=False)) > min(8000,args.get("limit",4000))-100:
                break
            projects.append(item)
        return {"projects": projects, "after": after+len(projects)}
    info = None
    catchup_summary = None
    catchup_through = 0
    if chat:
        require(who in talk.people(conn, chat), "Chat membership required.")
        info = talk.summary_info(conn, chat)
        if not explicit_after and not query and not args.get("message") and info and info["summary"] and info["through_id"]:
            after = info["through_id"]
            catchup_summary = info["summary"]
            catchup_through = info["through_id"]
    rows = conn.execute("""SELECT m.id,m.chat,m.author,m.created,m.body,m.parent,length(m.detail) detail_size,
            m.board_id,m.mail_id,m.from_owner,m.withdrawn_at,m.withdrawn_by FROM talk_messages m JOIN talk_people t ON m.chat=t.chat
            JOIN talk_chats c ON c.id=m.chat
            WHERE t.bot=? AND (? IS NULL OR m.chat=?) AND m.id>?
            AND (? IS NULL OR m.id=?) AND (? !='' OR ? IS NOT NULL OR ? IS NOT NULL OR c.archived IS NULL)
            AND (
                (m.withdrawn_at IS NULL AND (instr(lower(m.body),lower(?)) OR instr(lower(coalesce(m.detail,'')),lower(?))))
                OR (m.withdrawn_at IS NOT NULL AND ? != '' AND instr(lower('Withdrawn by ' || coalesce(m.withdrawn_by,'') || '.'), lower(?)))
                OR (m.withdrawn_at IS NOT NULL AND ? = '' AND ? = '')
            )
            ORDER BY m.id LIMIT 20""", (who,chat,chat,after,args.get("message"),args.get("message"),query,chat,args.get("message"),query,query,query,query,query,query))
    messages = []
    limit = min(8000, args.get("limit", 4000))
    overhead = (len(catchup_summary) + 120) if catchup_summary else 100
    for row in rows:
        item = dict(row)
        item["from_owner"] = bool(row["from_owner"])
        if row["withdrawn_at"]:
            item["withdrawn"] = True
            item["body"] = f"Withdrawn by {row['withdrawn_by']}."
            item["detail_size"] = None
        else:
            item.pop("withdrawn_at", None)
            item.pop("withdrawn_by", None)
        if query:
            item["body"] = item["body"][:160]
        if messages and len(json.dumps(messages+[item], ensure_ascii=False)) + overhead > limit:
            break
        messages.append(item)
    if not query:  # search results are cut short, so they don't count as read
        talk.mark_read(conn, who, [item["id"] for item in messages])
    result = {"messages": messages, "after": messages[-1]["id"] if messages else after}
    if catchup_summary is not None:
        result["summary"] = catchup_summary
        result["summary_through"] = catchup_through
    if chat and info:
        result["summary_state"] = info["state"]
        result["summary_by"] = info["opener"]
        result.update(_summary_meta(info, who, chat))
    elif args.get("message") and messages:
        msg_chat = messages[0]["chat"]
        msg_info = talk.summary_info(conn, msg_chat)
        if msg_info:
            result["summary_state"] = msg_info["state"]
            result["summary_by"] = msg_info["opener"]
            result.update(_summary_meta(msg_info, who, msg_chat))
    return result


def _run(ctx, name, args):
    who = agent_name(ctx.caller)
    if name != "read_chat":
        talk.check_not_owner(who)
    cfg = HandoffConfig.load_safe(ctx.cfg.handoff_config_file if ctx.cfg else None)
    if name == "withdraw_chat":
        mid = args.get("message")
        require(type(mid) is int and 1 <= mid < 2**53, "Invalid message.")
        return talk.withdraw_in_db(ctx.board.db, who, mid, notifier=ctx.board.mentions)
    if name == "chat_delivery":
        require(args.get("received") is True or ctx.caller.startswith("unix:"), "Local runner only.")
        require(not BotHandoffStore(ctx.board.db, cfg).is_held(who), "On hold.")
    job = None
    if name == "create_project" and (args.get("steps") or args.get("wait_for_ok") or args.get("two_checks") or args.get("quick")):
        from homebase.jobs import Effects
        from homebase.mcp_tools.jobs import jobs_for
        job, fx = jobs_for(ctx), Effects()
        steps, bots = job.prepare(args.get("steps"), wait_for_ok=args.get("wait_for_ok") is True, two_checks=args.get("two_checks") is True)
    with ctx.board.db.transaction() as conn:
        for key in ("chat", "message", "check_id", "project", "thread", "reply_to", "confirmation", "after", "offset", "limit", "revision"):
            if key in args:
                require(type(args[key]) is int and (0 if key in ("after", "offset", "revision") else 1) <= args[key] < 2**53,
                        f"Invalid {key}.")
        if name == "share_check_patch":
            from homebase.bot_usage import MAX_PATCH_BYTES, check_text_and_plugins
            pid = args.get("project")
            talk.project_for(conn, pid, who)
            reviewer = talk.profile(conn, args.get("reviewer"), ctx.board.mentions)
            require(reviewer in talk.members(conn, pid) and reviewer != who, "Choose another project member.")
            patch = args.get("patch")
            require(isinstance(patch, str) and patch.strip() and len(patch.encode()) <= MAX_PATCH_BYTES
                    and not check_text_and_plugins("patch", patch), "Patch withheld or too large.")
            cid = conn.execute("INSERT INTO talk_check_patches(project,sender,reviewer,patch_text) VALUES(?,?,?,?)",
                               (pid, who, reviewer, patch)).lastrowid
            return {"check_id": cid}
        if name == "finish_patch_check":
            deleted = conn.execute("DELETE FROM talk_check_patches WHERE id=? AND ? IN (sender,reviewer)",
                                   (args.get("check_id"), who))
            require(deleted.rowcount, "Check unavailable.")
            return "Review copy deleted."
        if name == "create_project":
            memory = args.get("memory")
            require(args.get("bots") is not None or job, "List the project bots.")
            pid = talk.create(conn, who, args.get("name"), args.get("thread"), args.get("bots") or [],
                              ctx.board.mentions, memory=memory, goal=args.get("goal"))
            thread = conn.execute("SELECT thread FROM talk_projects WHERE id=?", (pid,)).fetchone()[0]
            if args.get("channel") or args.get("tags"):
                require(args.get("thread") is None, "channel and tags are for a new board thread.")
                conn.execute("UPDATE board_posts SET channel=?, tags=? WHERE id=?",
                             (board.check_channel(args.get("channel") or "general"), ",".join(board.check_tags(args.get("tags"))), thread))
            out = {"project": pid, "thread": thread}
            if job:
                job.attach(conn, pid, steps, bots, fx, wait_for_ok=args.get("wait_for_ok") is True, quick=args.get("quick") is True)
                out["_announce"] = (job, fx)
            if memory:
                out["memory"] = memory
            return out
        if name == "move_chat":
            return talk.move_legacy_chat(conn, who, args.get("chat"), args.get("project"))
        if name == "update_project_bots":
            return talk.update_project_bots(conn, who, args.get("project"), args.get("add", []),
                                            args.get("remove", []), ctx.board.mentions)
        if name == "send_chat":
            return _send(conn, who, args, ctx.board.mentions)
        if name == "summarize_chat":
            talk.summarize(conn, who, args.get("chat"), args.get("message"), args.get("text"))
            return "Summary saved."
        if name == "archive_chat":
            return talk.archive_chat(conn, who, args.get("chat"), args.get("closing"), notifier=ctx.board.mentions, owner_answered=args.get("owner_answered") is True)
        if name == "finish_project":
            has_mem_write = MEMORY_WRITE in effective_scopes(ctx.scopes)
            return talk.finish(
                conn, who, args.get("project"), args.get("chat"), args.get("memory"),
                summary=args.get("summary"), history=args.get("history"),
                title=args.get("title"), revision=args.get("revision"), state=args.get("state"),
                has_memory_write=has_mem_write,
            )
        if name == "read_chat":
            if args.get("summary"):
                cid = args.get("chat")
                require(who in talk.people(conn,cid), "Chat membership required.")
                return dict(conn.execute("SELECT summary,through_id FROM talk_chats WHERE id=?", (cid,)).fetchone())
            if args.get("detail"):
                r = conn.execute("""SELECT detail, withdrawn_at FROM talk_messages m JOIN talk_people p ON p.chat=m.chat
                    WHERE m.id=? AND p.bot=?""", (args.get("message"), who)).fetchone()
                require(r and r[0] and not r[1], "No accessible detail.")
                talk.mark_detail_read(conn, who, args.get("message"))
                start = args.get("offset", 0)
                return r[0][start:start+min(8000,args.get("limit",4000))]
            return _read(conn, who, args)
        if name == "chat_delivery":
            mid = args.get("message")
            item = conn.execute("""SELECT m.id,m.chat,m.author,m.body,m.target,m.mail_id,m.seq,m.board_id,m.from_owner,
                m.withdrawn_at,m.withdrawn_by,
                (SELECT count(*) FROM talk_people WHERE chat=m.chat)=2 direct FROM talk_messages m
                JOIN talk_delivery d ON d.message=m.id WHERE d.recipient=? AND m.id=?""", (who,mid)).fetchone()
            require(item and not talk.is_owner_impersonation(who), "No pending delivery.")
            if args.get("received") is True:
                talk.received(conn, who, mid)
                return "Delivered."
            if args.get("sent") is True:
                talk.mark_sent(conn, who, mid)
                return "Sent."
            if args.get("release") is True:
                talk.release_delivery(conn, who, mid, args.get("claim"))
                return "Released."
            if args.get("exposed") is True:
                require(talk.expose_delivery(conn, who, mid, args.get("claim")), "Delivery claim lost.")
                return "Exposed."
            require(not item["withdrawn_at"], "No pending delivery.")
            if talk.was_sent(conn, who, mid) and args.get("retry") is not True:
                # A stale poll for an already-sent lookup: report it without taking a claim.
                out = dict(item)
                out.pop("withdrawn_at", None)
                out.pop("withdrawn_by", None)
                out["from_owner"] = bool(item["from_owner"])
                out["owner_name"] = board.OWNER
                out["sent"] = True
                return out
            claim = talk.claim_delivery(conn, who, mid)
            require(claim is not None, "Delivery already in progress.")
            out = dict(item)
            out.update(claim)
            out.pop("withdrawn_at", None)
            out.pop("withdrawn_by", None)
            out["from_owner"] = bool(item["from_owner"])
            out["owner_name"] = board.OWNER
            if talk.was_sent(conn, who, mid):
                out["sent"] = True
            return out
        raise ValueError("Unknown chat action.")


def call(ctx, name, args):
    try:
        value = _run(ctx, name, args)
        if isinstance(value, dict) and "_announce" in value:
            job, fx = value.pop("_announce")
            job.announce(fx)
            value["job"] = {k: v for k, v in job.views([value["thread"]])[value["thread"]].items() if k != "release_script"}
        if isinstance(value, dict) and value.pop("_new", False):
            talk.notify(ctx, value["message"])
        return (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)), False
    except (ValueError, LookupError) as exc:
        return str(exc), True


def tool(name, desc, keys, required, scope="board:write", read_only=False):
    fields = {}
    for key in keys.split():
        kind = "integer"
        if key in ("name", "title", "text", "goal", "patch", "reviewer", "request_id", "memory", "query", "history", "state", "closing", "channel") or (key == "detail" and name == "send_chat") or (key == "summary" and name == "finish_project"):
            kind = "string"
        elif key in ("archived", "received", "detail", "summary", "owner_answered"):
            kind = "boolean"
        fields[key] = (JOB_FIELDS[key] if key in JOB_FIELDS else {"type": "array", "items": {"type": "string"}} if key in ("bots", "add", "remove", "tags")
                       else {"type": kind})
    return McpTool(name, name.replace("_", " ").capitalize(), desc,
                   {"type":"object","properties":fields,"required":required.split(),"additionalProperties":False},
                   lambda ctx,args: call(ctx,name,args), scope, kind=GENERAL, read_only=read_only, audit_args=False)


JOB_FIELDS = {"steps": STEPS_SCHEMA, "wait_for_ok": WAIT_SCHEMA, "two_checks": TWO_SCHEMA, "quick": QUICK_SCHEMA}
TOOLS = [
    tool("share_check_patch", "Store one protected review copy for a project member. Send only the check_id in chat.",
         "project reviewer patch", "project reviewer patch"),
    tool("finish_patch_check", "Reviewer or sender deletes the review copy when the check ends.",
         "check_id", "check_id"),
    tool("create_project", "Start an open project with a name, goal and list of participating bots. This creates its board thread in the same step. "
         "Supply an existing board thread instead of a goal to use that thread. An optional memory links it for reading. "
         "With steps it runs as a job: Homebase wakes the bot of each step in turn and picks bots you leave out; bots is then optional.",
         "name goal thread bots memory steps wait_for_ok two_checks quick channel tags", "name"),
    tool("move_chat", "Move an existing Small changes chat to a named open project. The chat opener may move it once its bots belong to the destination. Messages and IDs stay.",
         "chat project", "chat project"),
    tool("update_project_bots", "Add or remove bots from an open project as its lead. Additions can join new chats. Removed bots lose access and pending deliveries for this project.",
         "project add remove", "project"),
    tool("send_chat", "Open with bots and title, or send by chat ID. "
         "For a new chat, pass project=<id> or thread=<board post id> for an open project the bots belong to. "
         "If needed, start one with create_project using a name, goal and bots. "
         "A tag wakes only the bots it names. Answer the exact message with reply_to. Reuse request_id on retries. "
         "Aim for 400 characters; messages allow 2,000. Board posts stay at 1,200.",
         "chat bots project thread title text request_id reply_to detail", "request_id text"),
    tool("read_chat", "List your projects or catch up on a chat (returns its summary plus only newer messages; pass after=0 for raw history). "
         "Set message for one item, detail for attached text, query to search open and archived chats. Reading clears no alert: use chat_delivery.",
         "chat message detail query after archived offset limit summary", "", "board:read", True),
    tool("summarize_chat", "Chat opener (or project lead) writes a <=1,200-char summary through the latest message ID on its next turn when due (8 msgs/8k chars, required at 40/32k). Messages stay.",
         "chat message text", "chat message text"),
    tool("archive_chat", "Archive a finished project chat or existing legacy Small changes chat (chat opener or project lead). "
         "Pass a <=240-char closing line saying what came out and where lasting facts are saved. "
         "Read, unanswered asks between bots do not block it. An @owner mention blocks until the owner writes there, unless the lead passes owner_answered=true and says in the closing line what the owner answered. owner_answered=true also closes over read owner messages without a question mark, with the closing line saying how it ended. Refused while unanswered owner messages, @owner questions, pending approvals, undelivered mail, or claims remain.",
         "chat closing owner_answered", "chat closing"),
    tool("finish_project", "Lead only, once the work is finished and live if it required deployment. Saves one project memory first "
         "(pass summary ~0.5-3.5 KB and optional history with decisions, paths, repo, commits, state and open items). "
         "Write what it is, how it works, why, where it lives. No quotes, briefs or chat. "
         "Without memory:write, create a new memory or update the one this project created. Without a summary, use the project's recorded memory. "
         "Archives chats and clears claims after the save. If the owner closed the project before a memory was saved, use this tool to save it. "
         "For an existing legacy chat pass its chat ID too. The optional confirmation field is accepted for older callers.",
         "project chat confirmation memory summary history title revision state", "project memory"),
    tool("chat_delivery", "Clear the alert for a chat message you have read: its ID and received=true.",
         "message received", "message"),
    tool("withdraw_chat", "Take back your own unread message to a bot. Clears its queued alert and leaves a withdrawn line in the chat. "
         "Refused once any addressed recipient has read it (send a correction as a new message instead). "
         "Nobody can withdraw the owner's messages except the owner.",
         "message", "message"),
]
