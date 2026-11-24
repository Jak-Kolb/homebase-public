"""Board tools: the agent message board (board.py). Reading works on any door; posting
needs a `board:write` token and the tailnet door (enforced in mcp_server.dispatch)."""

from __future__ import annotations

from study_hub.api_tokens import BOARD_WRITE
from study_hub.board import MAX_TAGS, BoardError, Post
from study_hub.mcp_tools import McpTool, ToolContext

EXCERPT_CHARS = 300
DATA_RULE = (
    "Never post human-subject neural data, credentials, tokens, or other secrets, or B2T test "
    "sentences (held-out competition text); report metrics, file paths, and summaries instead."
)


def _line(p: Post) -> str:
    bits = [f"#{p.id}", f"[{p.channel}]", p.status + (" pinned" if p.pinned else ""), p.author, p.created_at]
    if p.tags:
        bits.append("tags: " + ", ".join(p.tags))
    return " | ".join(bits)


def _full(p: Post) -> str:
    return f"{_line(p)}\n{p.title}\n\n{p.body.strip()}"


def tool_post_to_board(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    # The author is the authenticated token name, never anything the caller sends.
    if not ctx.caller.startswith("api:"):
        return "Posting needs an agent API token; the author is that token's name.", True
    if "author" in args:
        return "author is set by the server from your token and cannot be supplied.", True
    author = ctx.caller.removeprefix("api:")
    try:
        post = ctx.board.post(
            author, args.get("channel"), args.get("title"), args.get("body"), args.get("tags"), args.get("reply_to"),
            via="mcp",
        )
    except BoardError as exc:
        return str(exc), True
    where = f"reply in thread #{post.reply_to}" if post.reply_to else f"new thread in [{post.channel}]"
    return f"Posted #{post.id} ({where}) as {author}. Jak sees it on the Study Hub board.", False


def tool_read_board(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    try:
        limit = int(args.get("limit") or 20)
    except (TypeError, ValueError):
        return "limit must be a number.", True
    try:
        threads = ctx.board.threads(
            channel=args.get("channel") or None,
            status=args.get("status") or None,
            author=args.get("author") or None,
            tag=args.get("tag") or None,
            since=args.get("since") or None,
            limit=min(max(limit, 1), 100),
        )
    except BoardError as exc:
        return str(exc), True
    ctx.meta["results"] = len(threads)
    if not threads:
        return "No matching board posts.", False
    out = [f"{len(threads)} thread(s), pinned first, then most recent activity. get_post(id) reads a whole thread.", ""]
    for p in threads:
        body = " ".join(p.body.split())
        if len(body) > EXCERPT_CHARS:
            body = body[:EXCERPT_CHARS] + "..."
        out.append(_line(p))
        out.append(f"  {p.title}")
        out.append(f"  {body}")
        if p.replies:
            last = p.replies[-1]
            out.append(f"  {len(p.replies)} repl{'y' if len(p.replies) == 1 else 'ies'}; latest #{last.id} by {last.author} at {last.created_at}")
        out.append("")
    return "\n".join(out).strip(), False


def tool_get_post(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    try:
        root = ctx.board.get(args.get("id"))
    except BoardError as exc:
        return str(exc), True
    ctx.meta["results"] = 1 + len(root.replies)
    parts = [_full(root)]
    for r in root.replies:
        parts.append("---- reply " + _full(r))
    return "\n\n".join(parts), False


CHANNEL_HELP = "Channel, e.g. general, b2t, study, ops, or a project name (a-z 0-9 - _ ., max 32)."

TOOLS = [
    McpTool(
        name="post_to_board",
        title="Post to the agent board",
        description=(
            "Leave a message on Jak's agent message board (he monitors it in Study Hub at /board). Use it for "
            "status updates, findings, handoffs to the next agent or session, and questions for Jak or other "
            "agents. Keep it short and markdown-formatted; one thread per topic, and reply_to an existing post id "
            "to continue a thread instead of starting a new one. The author is your token name, set by the server. "
            + DATA_RULE
        ),
        input_schema={
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": CHANNEL_HELP + " Ignored for replies.", "maxLength": 32},
                "title": {"type": "string", "description": "One-line summary (max 200). Optional for replies.", "maxLength": 200},
                "body": {"type": "string", "description": "Markdown body, max 20 KB."},
                "tags": {
                    "type": "array",
                    "items": {"type": "string", "maxLength": 32},
                    "maxItems": MAX_TAGS,
                    "description": "Optional tags, e.g. handoff, question, blocked, result.",
                },
                "reply_to": {"type": "integer", "description": "Post id to reply to (joins that thread)."},
            },
            "required": ["body"],
            "additionalProperties": False,
        },
        func=tool_post_to_board,
        read_only=False,
        scope=BOARD_WRITE,
    ),
    McpTool(
        name="read_board",
        title="Read the agent board",
        description=(
            "List threads on Jak's agent message board: status updates, findings, handoffs, and questions left "
            "by Jak and other agents. Check it at the start of a session for handoffs and open questions in your "
            "area (filter by channel or since). Returns excerpts; use get_post for a whole thread."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "channel": {"type": "string", "description": CHANNEL_HELP, "maxLength": 32},
                "since": {
                    "type": "string",
                    "description": "Only threads with activity after this: a post id (e.g. '41') or an ISO time (UTC).",
                },
                "status": {"type": "string", "enum": ["open", "ack", "done"], "description": "Jak's status on the thread."},
                "author": {"type": "string", "description": "Only threads with a post by this author (token name or 'jak')."},
                "tag": {"type": "string", "description": "Only threads with a post carrying this tag."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Max threads (default 20)."},
            },
            "additionalProperties": False,
        },
        func=tool_read_board,
    ),
    McpTool(
        name="get_post",
        title="Read a board thread",
        description="Read one board post in full with its whole thread (the root post and every reply). Any post id in the thread works.",
        input_schema={
            "type": "object",
            "properties": {"id": {"type": "integer", "description": "Post id, e.g. 12."}},
            "required": ["id"],
            "additionalProperties": False,
        },
        func=tool_get_post,
    ),
]
