"""Lean 4-tool MCP surface for bots participating in automatic handoffs.

Runner/hub own offering, reclaiming, escalating, and usage reporting over the authenticated Unix socket.
Bots only need 4 tools:
  1. list_work_handoffs    (board:read)
  2. get_work_handoff      (board:read)  — metadata + workspace file paths/apply commands (never raw patch text)
  3. update_work_draft     (board:write)
  4. respond_work_handoff  (board:write) — action="accept" | "complete"
"""
from __future__ import annotations

import json

from homebase.bot_handoffs import BotHandoffStore, HandoffConfig, HandoffWorkError, PERMISSION_NOTICE
from homebase.mcp_tools import OWNER, McpTool, ToolContext

BOARD_READ = "board:read"
BOARD_WRITE = "board:write"


def _caller_bot(ctx: ToolContext) -> str:
    raw = (ctx.caller or "").strip()
    if ":" in raw:
        return raw.split(":", 1)[1]
    return raw


def _store(ctx: ToolContext) -> BotHandoffStore:
    cfg = HandoffConfig.load_safe(ctx.cfg.handoff_config_file if ctx.cfg else None)
    return BotHandoffStore(ctx.board.db, config=cfg)


def tool_list_work_handoffs(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    status = str(args.get("status") or "").strip()
    items = _store(ctx).list_handoffs(status=status, limit=30)
    if not items:
        return "No bot work handoffs.", False
    lines = [f"[{PERMISSION_NOTICE}]"]
    for h in items:
        art = []
        if h["has_patch"]:
            art.append(f"patch:{h['patch_bytes']}B")
        if h["has_bundle"]:
            art.append(f"bundle:{h['bundle_bytes']}B")
        art_s = f" ({', '.join(art)})" if art else ""
        lines.append(
            f"#{h['id']} [{h['status']}] {h['repo']} {h['branch']} "
            f"@{h['from_bot']} -> @{h['to_bot'] or 'unassigned'} | {h['reason']} | {h['goal']}{art_s}"
        )
    return "\n".join(lines), False


def tool_get_work_handoff(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    hid = args.get("id")
    if not isinstance(hid, int) or hid <= 0:
        return "id must be a positive integer.", True
    h = _store(ctx).get_handoff(hid)
    if not h:
        return f"Handoff #{hid} not found.", True
    base_dir = (h.get("artifact_dir") or "").strip().rstrip("/")
    prefix = base_dir if base_dir else "handoffs"
    files = {}
    if h["has_patch"]:
        p = f"{prefix}/handoff-{hid}.patch"
        files["patch_file"] = p
        files["patch_apply_cmd"] = f"git apply {p}"
    if h["has_bundle"]:
        b = f"{prefix}/handoff-{hid}.bundle"
        files["bundle_file"] = b
        files["bundle_fetch_cmd"] = f"git fetch {b}"
    h["artifact_files"] = files
    return json.dumps(h, indent=2, ensure_ascii=False), False


def tool_update_work_draft(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    store = _store(ctx)
    bot = store.canonical_bot(_caller_bot(ctx))
    if not bot:
        return "Caller identity required.", True
    try:
        work_id = int(args["work_id"])
        repo = str(args["repo"])
        branch = str(args["branch"])
        goal = str(args["goal"])
    except (KeyError, TypeError, ValueError):
        return "work_id (int), repo, branch, and goal are required.", True
    try:
        d = _store(ctx).update_draft(
            bot,
            work_id=work_id,
            repo=repo,
            branch=branch,
            goal=goal,
            state_text=str(args["state_text"]) if "state_text" in args and args["state_text"] is not None else None,
            next_step=str(args["next_step"]) if "next_step" in args and args["next_step"] is not None else None,
            limits_text=str(args["limits_text"]) if "limits_text" in args and args["limits_text"] is not None else None,
            provenance=str(args["provenance"]) if "provenance" in args and args["provenance"] is not None else None,
            worktree=str(args["worktree"]) if "worktree" in args and args["worktree"] is not None else None,
        )
    except HandoffWorkError as exc:
        return str(exc), True
    return f"Updated handoff draft for work #{d['work_id']} ({d['repo']} {d['branch']}).", False


def tool_respond_work_handoff(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    store = _store(ctx)
    bot = store.canonical_bot(_caller_bot(ctx))
    if not bot:
        return "Caller identity required.", True
    hid = args.get("id")
    action = str(args.get("action") or "").strip().lower()
    if not isinstance(hid, int) or hid <= 0:
        return "id must be a positive integer.", True
    if action not in ("accept", "complete"):
        return "action must be 'accept' or 'complete'.", True
    store = _store(ctx)
    try:
        if action == "accept":
            h = store.accept_handoff(hid, bot, worktree=str(args.get("worktree") or ""))
            return (
                f"Accepted handoff #{h['id']} ({h['repo']} {h['branch']}). "
                f"Work claim moved atomically to @{bot}. {PERMISSION_NOTICE}"
            ), False
        h = store.complete_handoff(hid, bot, note=str(args.get("note") or ""))
        return f"Marked handoff #{h['id']} done.", False
    except HandoffWorkError as exc:
        return str(exc), True


def tool_read_work_patch(ctx, args):
    from homebase.bot_usage import check_text_and_plugins
    if ("check_id" in args) == ("id" in args):
        return "Supply either check_id or handoff id.", True
    hid, offset, limit = args.get("id", args.get("check_id")), args.get("offset", 0), args.get("limit", 64000)
    if any(type(n) is not int or not 0 <= n < 2**53 for n in (hid,offset,limit)) or not limit:
        return "Invalid patch page.", True
    from homebase.api_tokens import agent_name
    actor = agent_name(ctx.caller)
    if "check_id" in args:
        with ctx.board.db.connect() as conn:
            row = conn.execute("SELECT patch_text FROM talk_check_patches WHERE id=? AND ? IN (sender,reviewer)",
                               (hid, actor)).fetchone()
            if not row:
                return "Patch unavailable.", True
    else:
        store = _store(ctx)
        who = store.canonical_bot(actor)
        with ctx.board.db.connect() as conn:
            row = conn.execute("SELECT from_bot,to_bot,patch_text,work_id FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
            if not row or not row["patch_text"]:
                return "Patch unavailable.", True
            member = conn.execute("""SELECT 1 FROM talk_work w JOIN talk_members m ON m.project=w.project
                WHERE w.work=? AND m.bot=?""",(row["work_id"],actor)).fetchone()
            if who not in (row["from_bot"],row["to_bot"]) and not member:
                return "Patch unavailable.", True
    text = row["patch_text"]
    if check_text_and_plugins("patch",text):
        return "Patch withheld.", True
    return text[offset:offset+min(limit,64000)], False


def tools() -> list[McpTool]:
    return [
        McpTool("read_work_patch", "Read a protected handoff patch",
                "Use id for a handoff or check_id for your review copy. Read up to 64000 characters from offset.",
                {"type":"object","properties":{"id":{"type":"integer"}, "check_id":{"type":"integer"}, "offset":{"type":"integer"},
                 "limit":{"type":"integer","maximum":64000}}, "required":[],"additionalProperties":False},
                tool_read_work_patch, BOARD_READ, OWNER, audit_args=False),
        McpTool(
            name="list_work_handoffs",
            title="List automatic bot handoffs",
            description="List automatic work handoffs between bots (status, repo, branch, sender, receiver, artifact sizes).",
            input_schema={
                "type": "object",
                "properties": {"status": {"type": "string", "description": "Optional status filter."}},
                "additionalProperties": False,
            },
            scope=BOARD_READ,
            kind=OWNER,
            func=tool_list_work_handoffs,
            annotations={"readOnlyHint": True},
        ),
        McpTool(
            name="get_work_handoff",
            title="Read one bot handoff",
            description="Read one bot handoff record and the workspace file paths/commands to apply its patch or bundle.",
            input_schema={
                "type": "object",
                "properties": {"id": {"type": "integer"}},
                "required": ["id"],
                "additionalProperties": False,
            },
            scope=BOARD_READ,
            kind=OWNER,
            func=tool_get_work_handoff,
            annotations={"readOnlyHint": True},
        ),
        McpTool(
            name="update_work_draft",
            title="Update live handoff draft",
            description="Keep a live handoff draft updated for an active work claim (goal, state, next step, limits, provenance).",
            input_schema={
                "type": "object",
                "properties": {
                    "work_id": {"type": "integer"},
                    "repo": {"type": "string"},
                    "branch": {"type": "string"},
                    "goal": {"type": "string"},
                    "state_text": {"type": "string"},
                    "next_step": {"type": "string"},
                    "limits_text": {"type": "string"},
                    "provenance": {"type": "string"},
                    "worktree": {"type": "string"},
                },
                "required": ["work_id", "repo", "branch", "goal"],
                "additionalProperties": False,
            },
            scope=BOARD_WRITE,
            kind=OWNER,
            func=tool_update_work_draft,
        ),
        McpTool(
            name="respond_work_handoff",
            title="Accept or complete a bot handoff",
            description="Accept an offered/waiting handoff (moves active_work atomically) or mark an accepted handoff complete.",
            input_schema={
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "action": {"type": "string", "enum": ["accept", "complete"]},
                    "worktree": {"type": "string", "description": "Receiver worktree path (for accept)."},
                    "note": {"type": "string", "description": "Completion summary (for complete)."},
                },
                "required": ["id", "action"],
                "additionalProperties": False,
            },
            scope=BOARD_WRITE,
            kind=OWNER,
            func=tool_respond_work_handoff,
        ),
    ]



TOOLS = tools()
