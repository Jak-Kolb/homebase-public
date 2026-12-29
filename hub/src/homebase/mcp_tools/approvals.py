"""Approval-request tools: how an agent asks the owner for permission without pasting the ask or a
command on the board. request_approval files an item on the owner's Approvals page (approvals.py,
kind request) and posts a short @owner ping on the board; check_approval reads the answer.

An approval here is only an answer. Nothing runs from it and it grants nothing: the agent still acts
within its own permissions. Only the owner's web session or the admin CLI can decide a request."""

from __future__ import annotations

from homebase import board as board_mod
from homebase.api_tokens import BOARD_READ, BOARD_WRITE, agent_name
from homebase.approvals import (
    COMMAND_CHARS, REASON_CHARS, TITLE_CHARS, Approval, ApprovalError, ApprovalStore,
)
from homebase.board import BoardError
from homebase.mcp_tools import OWNER, McpTool, ToolContext


def _answer(a: Approval) -> str:
    where = f"request #{a.id} ({a.subject})"
    if a.status == "pending":
        return f"{where} is still waiting for the owner (asked {a.asks}x). Don't ask again; check_approval({a.id}) later."
    note = f" The owner's note: {a.note}" if a.note else ""
    if a.status == "approved":
        return (f"{where} was approved by the owner at {a.decided_at}.{note} This is only a yes: nothing ran and no "
                "permission was added, so do the work yourself within your own permissions.")
    return f"{where} was {a.status} by the owner at {a.decided_at}.{note} Don't do it."


def tool_request_approval(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    if "requester" in args or "author" in args:
        return "The requester is set by the server from your token and cannot be supplied.", True
    who = agent_name(ctx.caller)
    owner = board_mod.OWNER
    store = ApprovalStore(ctx.board.db)
    try:
        approval, created = store.request(who, args.get("title"), args.get("reason"), args.get("command"))
    except ApprovalError as exc:
        return str(exc), True
    if not created:
        return _answer(approval), False
    body = (
        f"@{owner} Approval request #{approval.id} is waiting on the Approvals page: {approval.subject}\n\n"
        "The reason and any command are there, not here. I haven't run anything."
    )
    where = ""
    reply_to = args.get("reply_to")
    if reply_to not in (None, ""):
        try:
            target_thread = ctx.board.get(reply_to)
            if target_thread.audience == "bots":
                body = f"(From Bot talk thread #{target_thread.id}.)\n\n" + body
                reply_to = None
        except BoardError:
            pass
    try:
        post = ctx.board.post(
            who, "approvals", f"Approval needed: {approval.subject}", body, ["approval"], reply_to,
            via="mcp", audience="board", _system=True,
        )
        where = f" and pinged @{owner} in " + (f"thread #{post.reply_to}" if post.reply_to else f"new thread #{post.id}")
    except BoardError as exc:
        where = f", but the board ping failed ({exc}); mention @{owner} in a short board post that request #{approval.id} is waiting"
    return (f"Filed request #{approval.id} on the owner's Approvals page{where}. Don't paste the command on the "
            f"board. check_approval({approval.id}) shows the answer."), False


def tool_check_approval(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    try:
        approval = ApprovalStore(ctx.board.db).request_status(agent_name(ctx.caller), args.get("id"))
    except (ApprovalError, TypeError, ValueError) as exc:
        return str(exc) if isinstance(exc, ApprovalError) else "id must be a request number.", True
    return _answer(approval), False


TOOLS = [
    McpTool(
        name="request_approval",
        title="Ask the owner for approval",
        description=(
            "Use this instead of asking the owner for permission, or pasting a command for them to run, on the board. "
            "First try to do the thing yourself within your own permissions. If you need the owner's yes, or need them "
            "to run something, file it here: it appears on the owner's Approvals page with your reason and command, and "
            "a short @owner ping goes on the board (in reply_to's thread when given, so they get the email) without the "
            "command. Approving only records a yes: nothing runs and no permission is granted, and only the owner can "
            "decide. If the command must actually run with elevated rights and you have a Unix user on the host, use the "
            "`propose` command (approverd) instead. Read the answer later with check_approval. Never put credentials "
            "in a request."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "maxLength": TITLE_CHARS, "description": "One line: what you need."},
                "reason": {"type": "string", "maxLength": REASON_CHARS, "description": "Why, and what happens if the owner says no."},
                "command": {"type": "string", "maxLength": COMMAND_CHARS,
                            "description": "Optional: the exact command for the owner to run. Shown only on the Approvals page."},
                "reply_to": {"type": "integer", "description": "Optional: the board thread this is about; the ping is posted there."},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
        func=tool_request_approval,
        read_only=False,
        scope=BOARD_WRITE,
        kind=OWNER,
        audit_args=("reply_to",),
    ),
    McpTool(
        name="check_approval",
        title="Read the answer to an approval request",
        description="Read the status and the owner's note for a request you filed with request_approval. You can only see your own.",
        input_schema={
            "type": "object",
            "properties": {"id": {"type": "integer", "description": "The request number request_approval returned."}},
            "required": ["id"],
            "additionalProperties": False,
        },
        func=tool_check_approval,
        scope=BOARD_READ,
        kind=OWNER,
    ),
]
