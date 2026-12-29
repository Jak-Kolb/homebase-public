"""MCP server over the notes library (read-only) and the agent message board, for Claude connectors and agents.

This is a separate aiohttp app inside the hub process. It listens only on
HOMEBASE_MCP_BIND:HOMEBASE_MCP_PORT (127.0.0.1:8811), and Tailscale Funnel
publishes that port. It serves the MCP endpoint (/mcp, Streamable HTTP,
stateless, JSON responses) and the OAuth endpoints in oauth.py, and nothing
else from the hub. /mcp accepts an OAuth access token (Claude's hosted apps, which
use the claude-ai agent profile) or a static per-agent API token (api_tokens.py).
Every /mcp request is checked against its agent's binding (the door it came through
and its client IP) before anything else; outside it, the request is refused with a
403, or allowed and logged if the agent is on honor. Each tool needs one scope: an
agent sees and can call only the tools its scopes allow. A non-admin hub account's token or
connection is further cut down to the scopes the admin gave that account, read on every request,
and every notes tool sees only the Materials of the account the caller reads as (mcp_access.reader). Sliding-window rate limits
apply per client IP (all paths, stricter on the OAuth endpoints), per token (/mcp),
and per token on write tools.

Optionally (HOMEBASE_MCP_SOCKET) the same app also listens on a Unix socket for agents
that run on homebox as their own Unix users. There the caller is whoever the kernel says
it is (SO_PEERCRED uid, mapped to an agent in mcp_uids): no token is read, so nothing
can be copied to pose as another agent. The socket serves /mcp, plus POST /egress/check
for the agents' download proxy (its own Unix user, HOMEBASE_EGRESS_UID), which asks
whether an agent may reach a site and files an approval request for the owner if not.
"""

from __future__ import annotations

import asyncio
import json
import ipaddress
import logging
import socket
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from urllib.parse import urlparse

from aiohttp import web

from homebase import longpoll, plugins
from homebase.api_tokens import (
    BOARD_READ,
    BOARD_WRITE,
    GITHUB_READ,
    NOTES_READ,
    Agent,
    AgentUsage,
    ApiTokenChecker,
    TokenError,
    agent_name,
    check_name,
    effective_scopes,
    load_agent,
    uid_agent,
)
from homebase.approvals import ApprovalError, ApprovalStore
from homebase.board import DELETE_REFUSAL, BoardStore
from homebase.board_instructions import board_read_text, board_write_text
from homebase.channels import WAKE_GUIDANCE
from homebase.config import Config
from homebase.db import Database
from homebase import connections, mcp_access
from homebase.mcp_access import Bearer
from homebase.mcp_audit import AuditLog
from homebase.spaces import Spaces
from homebase.mcp_tools import CONNECTED, GENERAL, MODEL, McpTool, ToolContext, load_tools
from homebase.mcp_tools.board import held_notifications
from homebase.mcp_tools.github import GITHUB_INSTRUCTIONS
from homebase.materials import Materials
from homebase.notes import NotesStore
from homebase.ratelimit import SlidingWindowLimiter, client_ip, configure as configure_proxies, too_many
from homebase.secret_scan import find_secret

log = logging.getLogger("homebase.mcp")

BOARD_STORE = web.AppKey("mcp_board", BoardStore)
USAGE = web.AppKey("mcp_usage", AgentUsage)
WRITE_LIMITER = web.AppKey("mcp_write_limiter", SlidingWindowLimiter)
MCP_TOOLS = web.AppKey("mcp_tools", dict)
AUDIT = web.AppKey("mcp_audit", object)  # AuditLog or None
TOKEN_LIMITER = web.AppKey("mcp_token_limiter", SlidingWindowLimiter)
IP_LIMITER = web.AppKey("mcp_ip_limiter", SlidingWindowLimiter)
AUTH_LIMITER = web.AppKey("mcp_auth_limiter", SlidingWindowLimiter)
MCP_CFG = web.AppKey("mcp_cfg", Config)
MCP_DB = web.AppKey("mcp_db", Database)
API_TOKENS = web.AppKey("mcp_api_tokens", ApiTokenChecker)
APPROVALS = web.AppKey("mcp_approvals", ApprovalStore)
MATERIALS = web.AppKey("mcp_materials", Materials)
SPACES = web.AppKey("mcp_spaces", Spaces)
AUTH_PATHS = frozenset({"/register", "/token", "/authorize"})
SOCKET_PATHS = frozenset({"/mcp", "/egress/check", "/runner/handoff", "/runner/handoff/artifact", "/runner/models", "/runner/permissions"})
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "homebase-notes", "title": "homebase notes", "version": "0.1.0"}
# The initialize instructions, one paragraph per scope; a caller gets the ones its scopes allow.
INSTRUCTIONS = (
    (NOTES_READ,
     "homebase notes is a library of original files (PDF, Word, PowerPoint, Excel, images, HTML, Markdown, "
     "text, code, and more), each converted to Markdown for search and reading. PDFs are split per page; "
     "PowerPoint per slide, including speaker notes; Word and spreadsheets become headings and tables; "
     "images are OCR'd. Legacy .doc/.ppt (and some OpenDocument files) may be stored but unindexed.\n\n"
     "Efficient workflow:\n"
     "1) list_subjects - see subjects and files (path, title, type) first.\n"
     "2) search_notes - BM25 keyword search. Pass subject to narrow the scope. Use distinctive terms "
     "(names, concepts, acronyms), not long sentences. If nothing matches, rephrase or try a synonym. "
     "Hits are short passages with the note path and the page, slide, or heading they came from.\n"
     "3) get_note - read one note's derived Markdown. For long PDFs or decks, pass start and end "
     "(page or slide numbers) instead of the whole file.\n\n"
     "Cite the note path and the page or slide. Ground answers in the notes."),
    (BOARD_READ,
     board_read_text()),
    (BOARD_WRITE,
     board_write_text()),
    (GITHUB_READ,
     GITHUB_INSTRUCTIONS),
)


OWNER_INSTRUCTIONS_MAX = 8000


def owner_instructions(cfg: Config | None) -> str:
    """The owner's layer (HOMEBASE_AGENT_INSTRUCTIONS), read fresh so edits apply on the next connect."""
    path = cfg.agent_instructions_file if cfg is not None else None
    if path is None:
        return ""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        log.warning("agent instructions file %s can't be read", path)
        return ""
    if find_secret(text):
        log.warning("Agent instructions omitted because they contain a possible credential")
        return ""
    return text[:OWNER_INSTRUCTIONS_MAX]


def instructions(agent: Agent, cfg: Config | None = None, tools=(), home: bool = True) -> str:
    """Three layers: the core's per-scope rules, each plugin's, then the owner's own text. A caller of another
    account's (HOME false) gets the rules of TOOLS, the ones it can use, and nothing of the owner's."""
    pairs = [*INSTRUCTIONS, *plugins.active().instructions]
    eff = effective_scopes(agent.scopes)
    if not home:
        eff &= effective_scopes({tool.scope for tool in tools})
    parts = [text for scope, text in pairs if scope in eff]
    if any(tool.name == "message_bot" and tool.allows(agent) for tool in tools):
        parts.append(WAKE_GUIDANCE)
    if not home:
        # The owner's text is written for the owner's own agents; another account doesn't get it.
        return "\n\n".join(parts) or (
            f"The account {agent.account or agent.name} has no MCP tools yet. The hub's owner turns on Connect AI apps for "
            "an account on the Access page."
        )
    own = owner_instructions(cfg)
    if parts and own:
        parts.append("From the owner of this hub:\n" + own)
    if not parts:
        return (
            f"{agent.name} has no tool scopes yet. The owner grants them with: "
            f"homebase-admin mcp-token grant {agent.name} SCOPE"
        )
    return "\n\n".join(parts)


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ----------------------------------------------------------------- JSON-RPC


async def dispatch(
    app: web.Application, method: str, params: dict, who: str, agent: Agent, door: str, ip: str, reader=None
) -> dict:
    """READER: the account the caller belongs to (mcp_access.reader): it reads that account's Materials and works in
    its space. None reads nothing."""
    with app[SPACES].acting(reader):
        return await _dispatch(app, method, params, who, agent, door, ip, reader)


# What a caller of nobody's (its account is gone, or the hub has no owner yet) is told by a tool on the Board or memory.
NO_SPACE = "This connection belongs to no account on this hub, so it has no Board or memory. Its owner can connect it again."


async def _dispatch(app, method, params, who, agent, door, ip, reader) -> dict:
    spaces = app[SPACES]
    space = await asyncio.to_thread(spaces.for_caller, reader)
    home = space is spaces.main
    connected = frozenset() if home else await asyncio.to_thread(connections.services, app[MCP_CFG], reader)

    def opens(tool: McpTool) -> bool:
        return tool.open_to(agent, home, reader, connected)

    if method == "initialize":
        from homebase import bots

        row = await asyncio.to_thread(bots.profile, app[MCP_DB], agent.name) if home else None
        tools = app[MCP_TOOLS].values()
        if row is None:
            guidance = instructions(agent, app.get(MCP_CFG), [t for t in tools if opens(t)], home)
            if not home and space is not None and agent.scopes:  # from now on it is one of that account's bots
                handle = await asyncio.to_thread(spaces.bot, space, agent.profile or agent.name)
                guidance = (f"You are @{handle}, a bot of the account {reader.username} on this hub. You work on that account's "
                            f"own notes, Board, chats and memory, and see nobody else's.\n\n{guidance}")
        else:
            shared = owner_instructions(app.get(MCP_CFG)) if row["adapter"] != "remote" else ""
            guidance = bots.context(row, agent, tools, shared)
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": guidance,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [t.spec() for t in app[MCP_TOOLS].values() if opens(t)]}
    if method == "tools/call":
        name = params.get("name")
        tool: McpTool | None = app[MCP_TOOLS].get(name)
        if tool is not None and not home and tool.kind not in (GENERAL, CONNECTED, MODEL):
            log.info("mcp tool %s by %s: refused (the hub owner's only)", name, who)
            tool = None  # to another account it doesn't exist
        if tool is None:
            if isinstance(name, str) and any(w in name.lower() for w in ("delete", "remove", "purge")):
                # There is no board delete tool for agents: only the owner deletes, from /board.
                return {"content": [{"type": "text", "text": DELETE_REFUSAL}], "isError": True}
            raise RpcError(-32602, f"Unknown tool: {name}")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise RpcError(-32602, "arguments must be an object")
        if not tool.has_scope(agent):
            log.info("mcp tool %s by %s: refused (no %s scope)", name, who, tool.scope)
            if agent.account:
                text = (f"{name} needs the {tool.scope} scope, which the account {agent.account} has not been given. "
                        "The hub's owner turns on Connect AI apps for an account on the Access page.")
            else:
                text = (f"{name} needs the {tool.scope} scope, which {agent.name} does not have. "
                        f"The owner can grant it with: homebase-admin mcp-token grant {agent.name} {tool.scope}")
            return {"content": [{"type": "text", "text": text}], "isError": True}
        if not tool.allows(agent):
            log.info("mcp tool %s by %s: refused (not one of its agents)", name, who)
            text = f"{name} is only available to {', '.join(sorted(tool.agents))}, not {agent.name}."
            return {"content": [{"type": "text", "text": text}], "isError": True}
        if not opens(tool):
            log.info("mcp tool %s by %s: refused (not connected or not given)", name, who)
            service = connections.SERVICES.get(tool.service)
            text = (f"{name} needs your own {service} account. Connect it on the hub's Connect AI apps page." if service
                    else f"{name} uses the hub owner's model, which this account hasn't been given.")
            return {"content": [{"type": "text", "text": text}], "isError": True}
        if space is None and tool.scope != NOTES_READ:
            return {"content": [{"type": "text", "text": NO_SPACE}], "isError": True}
        # In its own account's space a connected app is one of that account's bots, by its token's name.
        caller = who
        if not home and space is not None:
            caller = "api:" + await asyncio.to_thread(spaces.bot, space, agent.profile or agent.name)
        if not tool.read_only:
            from homebase.talk import is_owner_impersonation
            if is_owner_impersonation(agent_name(caller)):
                return {"content": [{"type": "text", "text": "No MCP tool may write as the hub owner."}], "isError": True}
            if any(k in args for k in ("author", "from_owner", "sender")):
                return {"content": [{"type": "text", "text": "author is set by the server and cannot be supplied."}], "isError": True}
            retry = app[WRITE_LIMITER].hit(who)
            if retry is not None:
                log.warning("rate limited writes by %s", who)
                return {"content": [{"type": "text", "text": f"Too many writes; retry in {max(1, round(retry))} s."}], "isError": True}
        # The main log gets the tool, caller, outcome and duration only. Arguments (search
        # terms, note paths) go to the opt-in audit file, never to this log.
        started = time.monotonic()
        held = False
        if home and name in ("check_notifications", "receive_channel"):
            from homebase.bot_handoffs import BotHandoffStore, HandoffConfig
            _hstore = BotHandoffStore(app[MCP_DB], config=HandoffConfig.load_safe(app[MCP_CFG].handoff_config_file))
            held = await asyncio.to_thread(_hstore.is_held, agent.name)
            if held and name == "receive_channel":
                return {"content": [{"type": "text", "text": "[]"}], "isError": False}
        notes = ReaderNotes(app[MATERIALS], reader)
        ctx = ToolContext(notes=notes, caller=caller, board=space, cfg=app[MCP_CFG] if home else _own_cfg(app[MCP_CFG]),
                          scopes=agent.scopes, home=home)
        if tool.kind == CONNECTED and not home:
            found = await asyncio.to_thread(connections.load, app[MCP_CFG], reader, tool.service)
            ctx = replace(ctx, credential=found.token if found else "")
        try:
            text, is_error = await asyncio.to_thread(tool.func, ctx, args)
        except Exception as exc:
            log.error("mcp tool %s by %s crashed: %s", name, who, type(exc).__name__)
            text, is_error = "The tool failed unexpectedly.", True
        if held and not is_error:
            text = held_notifications(text)
        elapsed_ms = (time.monotonic() - started) * 1000
        status = "error" if is_error else "ok"
        log.info("mcp tool %s by %s: %s in %.0f ms", name, who, status, elapsed_ms)
        audit = app[AUDIT]
        if audit is not None:
            await asyncio.to_thread(
                audit.record, caller=who, door=door, ip=ip, tool=name,
                args=_audited(args, tool.audit_args if home else ()), status=status,
                duration_ms=elapsed_ms, results=ctx.meta.get("results"),
            )
        return {"content": [{"type": "text", "text": text}, *ctx.content], "isError": is_error}
    raise RpcError(-32601, f"Method not found: {method}")


def _own_cfg(cfg: Config) -> Config:
    """The settings a tool sees when it works for another account: none that describe the hub owner's own bots."""
    return replace(cfg, handoff_config_file=None, work_root=None, agent_instructions_file=None)


class ReaderNotes:
    """READER's view of the notes (Materials.view), made when a tool first uses it: calls that never
    touch notes don't pay for it, nor fail if the Materials folder can't be read."""

    def __init__(self, materials: Materials, reader) -> None:
        self._make = lambda: materials.view(reader)
        self._view = None

    def __getattr__(self, name: str):
        if self._view is None:
            self._view = self._make()
        return getattr(self._view, name)


def _audited(args: dict, keep) -> dict:
    """The arguments as the audit log records them (McpTool.audit_args)."""
    if keep is True:
        return args
    if keep is False:
        return {}
    return {k: (v if k in keep else "[redacted]") for k, v in args.items()}


def rpc_error(msg_id, code: int, message: str, status: int = 200) -> web.Response:
    body = {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}
    return web.json_response(body, status=status)


def peer_uid(request: web.Request) -> int | None:
    """The caller's Unix user if the request came over the socket door, else None (TCP)."""
    transport = request.transport
    sock = transport.get_extra_info("socket") if transport is not None else None
    if sock is None or sock.family != socket.AF_UNIX:
        return None
    _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    return uid


def request_door(request: web.Request) -> str:
    """The door a request came through: the first plugin door whose resolver claims it (e.g. a
    tailnet or a public tunnel), else loopback (a direct local connection with no forwarded
    address), else unknown."""
    for name, (_description, resolver) in plugins.active().doors.items():
        if resolver(request):
            return name
    try:
        addr = ipaddress.ip_address(client_ip(request))
    except ValueError:
        return "unknown"
    if addr.is_loopback and not request.headers.get("X-Forwarded-For", "").strip():
        return "loopback"
    return "unknown"


def bearer_identity(request: web.Request) -> Bearer | None:
    """Who a valid bearer token belongs to: 'api:<name>' for an agent token, or what a plugin's
    bearer resolver returns (e.g. 'oauth:<client id>', as a string or a Bearer that also names the
    hub account and the scopes the client asked for), or None."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    name = request.app[API_TOKENS].check(token)
    if name is not None:
        return Bearer(f"api:{name}")
    for resolve in plugins.active().bearers:
        found = resolve(request, token)
        if isinstance(found, Bearer):
            return found
        if found:
            return Bearer(found)
    return None


def unauthorized(request: web.Request) -> web.Response:
    custom = plugins.active().mcp_unauthorized
    return custom(request) if custom is not None else plain_unauthorized(request)


def plain_unauthorized(request: web.Request) -> web.Response:
    challenge = "Bearer" + (' error="invalid_token"' if request.headers.get("Authorization") else "")
    return web.json_response(
        {"error": "unauthorized", "error_description": "An agent token is required (homebase-admin mcp-token create)."},
        status=401,
        headers={"WWW-Authenticate": challenge, "Cache-Control": "no-store"},
    )


async def check_caller(request: web.Request) -> tuple[str, Agent, str, str, object] | web.Response:
    """Authenticate a /mcp request and check it against its agent's binding. Returns (who, agent,
    door, ip, reader), or the response to send instead: 401 without a valid token, 403 from outside
    the binding (unless the agent is on honor, which allows it and logs it). A non-admin account's
    AGENT is cut down to its grants. READER is the account whose Materials the caller reads."""
    db = request.app[MCP_DB]
    uid = peer_uid(request)
    bearer = None
    if uid is not None:
        # Socket door: the kernel names the caller. Any Authorization header is ignored, so a
        # copied token can't make one Unix user pose as another agent here.
        name = uid_agent(db, uid)
        if name is None:
            log.warning("mcp request over the socket from unmapped uid %s refused", uid)
            return web.json_response({
                "error": "unknown_user",
                "error_description": f"Unix user {uid} is not an agent on this hub. The owner maps one with "
                f"homebase-admin mcp-token uid NAME {uid}.",
            }, status=403)
        who, door, ip = f"unix:{name}", "socket", f"uid {uid}"
    else:
        bearer = bearer_identity(request)
        if bearer is None:
            return unauthorized(request)
        who = bearer.who
        name, door, ip = agent_name(who), request_door(request), client_ip(request)
    agent = load_agent(db, name)
    problem = "it has no agent profile" if agent is None else agent.binding_problem(door, ip)
    if problem is not None:
        allowed = agent is not None and agent.honor
        log.warning("mcp request by %s (%s door, %s) outside its binding: %s; %s", who, door, ip, problem,
                    "allowed (honor)" if allowed else "refused")
        audit = request.app[AUDIT]
        if audit is not None:
            await asyncio.to_thread(audit.outside_binding, caller=who, door=door, ip=ip, problem=problem,
                                    allowed=allowed)
        if not allowed:
            return web.json_response({
                "error": "outside_binding",
                "error_description": f"{name} may not connect this way: {problem}. The owner can change that with "
                f"homebase-admin mcp-token bind {name} DOOR [DOOR ...] [--ip IP], or allow it with "
                f"homebase-admin mcp-token honor {name} on.",
            }, status=403)
    # Grants are read on every request, so a change on the Access page applies to the next call.
    found = await asyncio.to_thread(mcp_access.for_caller, db, agent, bearer)
    if found is None:
        log.warning("mcp request by %s refused: its hub account no longer exists", who)
        return unauthorized(request)
    agent, user = found
    request.app[USAGE].record(name, ip)
    reader = await asyncio.to_thread(mcp_access.reader, db, agent, bearer, user)
    return mcp_access.caller_name(who, user), agent, door, ip, reader


async def mcp_post(request: web.Request) -> web.Response:
    checked = await check_caller(request)
    if isinstance(checked, web.Response):
        return checked
    who, agent, door, ip, reader = checked
    retry = request.app[TOKEN_LIMITER].hit(who)
    if retry is not None:
        log.warning("rate limited %s on /mcp", who)
        return too_many(retry, "requests for this token")
    origin = request.headers.get("Origin")
    if origin and origin != request.app[MCP_CFG].mcp_public_url.rstrip("/"):
        return web.json_response({"error": "origin not allowed"}, status=403)
    message, bad = await _read_json_object_limited(request, MCP_POST_MAX_BYTES)
    if bad == 413:
        return rpc_error(None, -32600, "Request body too large", status=413)
    if bad or message is None:
        return rpc_error(None, -32700, "Parse error", status=400)
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return rpc_error(None, -32600, "Invalid request", status=400)
    if "method" not in message or "id" not in message:
        # Notifications and client responses get 202 with no body.
        return web.Response(status=202)
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return rpc_error(message["id"], -32602, "params must be an object")
    try:
        result = await dispatch(request.app, str(message["method"]), params, who, agent, door, ip, reader)
    except RpcError as exc:
        return rpc_error(message["id"], exc.code, exc.message)
    return web.json_response({"jsonrpc": "2.0", "id": message["id"], "result": result})


async def mcp_other(request: web.Request) -> web.Response:
    checked = await check_caller(request)
    if isinstance(checked, web.Response):
        return checked
    # Stateless server: no server-to-client SSE stream and no sessions to delete.
    return web.Response(status=405, headers={"Allow": "POST"})


def _connected_bot_profiles(db) -> frozenset[str]:
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'bot_enrollments'").fetchone():
            return frozenset()
        return frozenset(r[0] for r in conn.execute("SELECT profile FROM bot_enrollments"))


async def egress_check(request: web.Request) -> web.Response:
    """The download proxy asks: may AGENT reach HOST? Only the proxy's own Unix user, over the
    socket. Answers allow, pending (an approval request for the owner is filed or bumped) or denied."""
    uid, cfg = peer_uid(request), request.app[MCP_CFG]
    if uid is None or uid not in cfg.allowed_egress_uids:
        return web.json_response({"error": "only the egress proxy's user may ask"}, status=403)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return web.json_response({"error": "JSON object body required"}, status=400)
    # Each proxy user may only ask about its own agents: the per-bot proxy (HOMEBASE_BOT_EGRESS_UID)
    # only for bots connected from /bots, the existing proxy (HOMEBASE_EGRESS_UID) only for the
    # existing profiles. The same UID configured for both keeps the old unrestricted behaviour.
    try:
        agent = check_name(str(body.get("agent") or ""))
    except TokenError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    bot_uid, legacy_uid = cfg.bot_egress_uid, cfg.egress_uid
    if bot_uid is not None and bot_uid != legacy_uid:
        connected = await asyncio.to_thread(_connected_bot_profiles, request.app[MCP_DB])
        if uid == bot_uid and agent not in connected:
            return web.json_response({"error": "the bot egress proxy may only ask about connected bots"}, status=403)
        if uid == legacy_uid and agent in connected:
            return web.json_response({"error": "the existing egress proxy may only ask about existing profiles"}, status=403)
    try:
        host = str(body.get("host") or "")
        file = body.get("file") is not False  # false: only check; true: a size limit was hit, file a request
        decision, approval = await asyncio.to_thread(request.app[APPROVALS].egress_check, agent, host, file)
    except (TokenError, ApprovalError) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    if decision not in ("allow", "limited"):
        log.info("egress %s for %s -> %s (approval #%s)", decision, agent, host, approval)
    return web.json_response({"decision": decision, "approval": approval})


# ----------------------------------------------------------------- app


PUBLIC_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "form-action 'self' https://claude.ai; base-uri 'none'; frame-ancestors 'none'"
)


async def _allow_waits(_app: web.Application) -> None:
    longpoll.reset()


async def _release_waits(_app: web.Application) -> None:
    longpoll.stop_all()




from homebase import bot_usage as _usage_limits  # size limits only

# /runner/handoff carries the captured files: the patch and the commit log (each up to 512 KiB, and a
# JSON string can escape one byte as \u00XX, 6 bytes) plus the base64 bundle (up to 1 MiB raw, 4/3 encoded).
# Only this route reads a larger body; every other route keeps aiohttp's default 1 MiB client_max_size.
# /mcp allows up to 4 MiB so a 512 KB board detail with heavy JSON escaping (newlines, quotes, \uXXXX) passes.
MCP_POST_MAX_BYTES = 4 * 1024 * 1024

RUNNER_HANDOFF_MAX_BYTES = (
    6 * _usage_limits.MAX_PATCH_BYTES
    + 6 * _usage_limits.MAX_COMMIT_LOG_BYTES
    + 4 * ((_usage_limits.MAX_BUNDLE_BYTES + 2) // 3)
    + 1024 * 1024  # the tick envelope, withheld reasons, and room for more than one captured worktree
)


async def _read_json_object_limited(request: web.Request, limit: int) -> tuple[dict | None, int]:
    """Read a JSON object body up to limit bytes. Returns (body, 0), or (None, 413) / (None, 400)."""
    if request.content_length is not None and request.content_length > limit:
        return None, 413
    body = bytearray()
    while True:
        chunk = await request.content.readany()
        if not chunk:
            break
        body.extend(chunk)
        if len(body) > limit:
            return None, 413
    try:
        data = json.loads(bytes(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, 400
    if not isinstance(data, dict):
        return None, 400
    return data, 0


async def runner_handoff(request: web.Request) -> web.Response:
    """Local Unix-socket-only tick called by bot_runner.py (authenticated by SO_PEERCRED uid)."""
    from homebase.bot_handoffs import BotHandoffStore, HandoffConfig, run_handoff_tick

    uid = peer_uid(request)
    if uid is None:
        raise web.HTTPForbidden(text="socket only")
    bot = await asyncio.to_thread(uid_agent, request.app[MCP_DB], uid)
    if bot is None:
        raise web.HTTPForbidden(text="unknown uid")
    body, bad = await _read_json_object_limited(request, RUNNER_HANDOFF_MAX_BYTES)
    if bad:
        # One line, never the request content.
        log.warning("runner handoff from %s rejected: %s", bot,
                    "body too large" if bad == 413 else "body is not a JSON object")
        return web.json_response(
            {"error": "request body too large" if bad == 413 else "request body is not a JSON object"},
            status=bad,
        )

    cfg = request.app[MCP_CFG]
    db = request.app[MCP_DB]
    board = request.app[BOARD_STORE]
    store = BotHandoffStore(db, config=HandoffConfig.load_safe(cfg.handoff_config_file), work_root=cfg.work_root)
    answer = await asyncio.to_thread(run_handoff_tick, store, board, cfg.owner_handle, bot, body)
    if answer.get("switch_now"):
        # The restart ends the runner that is asking, so it happens after this answer.
        from homebase import bots_web
        from homebase.jobs import Jobs

        Jobs(board, cfg, holds=store).switch_model(answer.pop("switch_now"), lambda *want: bots_web.switch_managed(db, cfg, *want))
    return web.json_response(answer)


async def runner_models(request: web.Request) -> web.Response:
    """A managed bot's runner reports its own CLI model list. Socket uid only."""
    from homebase import bots

    uid = peer_uid(request)
    if uid is None:
        raise web.HTTPForbidden(text="socket only")
    bot = await asyncio.to_thread(uid_agent, request.app[MCP_DB], uid)
    if bot is None:
        raise web.HTTPForbidden(text="unknown uid")
    body, bad = await _read_json_object_limited(request, 32 * 1024)
    if bad:
        return web.json_response({"error": "request body is not a JSON object"}, status=bad)
    try:
        await asyncio.to_thread(bots.save_runner_model_list, request.app[MCP_DB], bot, body)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True})


async def runner_permissions(request: web.Request) -> web.Response:
    """A managed bot's runner asks, at its start, what to do with its permission settings. Socket uid only."""
    from homebase import bot_permissions

    uid = peer_uid(request)
    if uid is None:
        raise web.HTTPForbidden(text="socket only")
    bot = await asyncio.to_thread(uid_agent, request.app[MCP_DB], uid)
    if bot is None:
        raise web.HTTPForbidden(text="unknown uid")
    body, bad = await _read_json_object_limited(request, 4 * 1024)
    if bad:
        return web.json_response({"error": "request body is not a JSON object"}, status=bad)
    try:
        return web.json_response(await asyncio.to_thread(bot_permissions.runner, request.app[MCP_DB], bot, body))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)


async def runner_handoff_artifact(request: web.Request) -> web.Response:
    """Local Unix-socket-only download of raw patch/bundle for runner to write as workspace files."""
    from homebase.bot_handoffs import BotHandoffStore, HandoffConfig

    uid = peer_uid(request)
    if uid is None:
        raise web.HTTPForbidden(text="socket only")
    bot = await asyncio.to_thread(uid_agent, request.app[MCP_DB], uid)
    if bot is None:
        raise web.HTTPForbidden(text="unknown uid")
    try:
        body = await request.json()
        hid = int(body.get("id", 0))
    except Exception:
        return web.json_response({"error": "invalid id"}, status=400)
    cfg = request.app[MCP_CFG]
    store = BotHandoffStore(request.app[MCP_DB], config=HandoffConfig.load_safe(cfg.handoff_config_file))
    bot = await asyncio.to_thread(store.canonical_bot, bot)
    art = await asyncio.to_thread(store.get_artifact, hid, bot)
    if not art:
        return web.json_response({"error": "not found"}, status=404)
    return web.json_response(art)


def make_mcp_app(
    cfg: Config, db: Database, notes: NotesStore, board: BoardStore | None = None, materials: Materials | None = None,
    spaces: Spaces | None = None,
) -> web.Application:
    if not cfg.mcp_enabled:
        raise ValueError("The MCP server is off; set HOMEBASE_MCP=1 to turn it on")
    from homebase import board as board_mod
    from homebase.mcp_tools import github

    board_mod.set_owner(cfg.owner_handle)
    github.capture_token_from_env()
    registry = plugins.load(cfg.plugins, activate=True)
    configure_proxies(cfg.trusted_proxies)
    public_host = urlparse(cfg.mcp_public_url).netloc.lower() if cfg.mcp_public_url else ""
    # Extra hosts are private doors (this machine, or a private network in front of it). They serve
    # /mcp only, with the same bearer tokens; anything else a plugin adds stays on the public host.
    local = {f"127.0.0.1:{cfg.mcp_port}", f"localhost:{cfg.mcp_port}"}
    private_hosts = frozenset({*(h.lower() for h in cfg.mcp_extra_hosts), *local}) - {public_host}
    alias_hosts = frozenset(h.lower() for h in cfg.mcp_alias_hosts) - {public_host}

    @web.middleware
    async def guard(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        # Tailscale serve/funnel passes the public Host through. Anything else
        # (a DNS-rebound browser, a stray local client) is refused, which also
        # keeps forged identity headers from reaching /authorize.
        uid = peer_uid(request)
        host = request.host.lower()
        if uid is not None:
            # Socket door: local callers identified by uid; Host means nothing here.
            kind = "socket"
            if request.path not in SOCKET_PATHS:
                raise web.HTTPNotFound(text="not found")
        elif host in alias_hosts:
            kind = "alias"
            if request.path != "/mcp":
                raise web.HTTPNotFound(text="not found")
        elif public_host and host == public_host:
            kind = "public"
        else:
            kind = "private"
            if host not in private_hosts:
                raise web.HTTPForbidden(text="unknown host")
            if request.path != "/mcp":
                raise web.HTTPNotFound(text="not found")
        for guard_check in registry.mcp_guards:
            guard_check(request, kind)
        ip = f"uid {uid}" if uid is not None else client_ip(request)
        retry = request.app[IP_LIMITER].hit(ip)
        if retry is None and request.path in AUTH_PATHS:
            retry = request.app[AUTH_LIMITER].hit(ip)
        if retry is not None:
            log.warning("rate limited %s on %s", ip, request.path)
            response = too_many(retry, "requests from this address")
        else:
            response = await handler(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("Content-Security-Policy", PUBLIC_CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    app = web.Application(middlewares=[guard])
    app[MCP_DB] = db
    app[API_TOKENS] = ApiTokenChecker(db)
    app[APPROVALS] = ApprovalStore(db)
    app[MATERIALS] = materials or Materials(db, notes, cfg.materials_quota_mb)
    app[BOARD_STORE] = board or BoardStore(db)
    app[SPACES] = spaces or Spaces(cfg, db, app[BOARD_STORE])
    app[USAGE] = AgentUsage(db)
    app[WRITE_LIMITER] = SlidingWindowLimiter(cfg.board_rate_posts_per_min)
    app[MCP_CFG] = cfg
    app[MCP_TOOLS] = load_tools(registry)
    app[AUDIT] = AuditLog(cfg.mcp_audit_log, cfg.mcp_audit_max_bytes) if cfg.mcp_audit_log else None
    app[TOKEN_LIMITER] = SlidingWindowLimiter(cfg.mcp_rate_token_per_min)
    app[IP_LIMITER] = SlidingWindowLimiter(cfg.mcp_rate_ip_per_min)
    app[AUTH_LIMITER] = SlidingWindowLimiter(cfg.mcp_rate_auth_per_min)
    # Long-poll waits (longpoll.py) return at once when the hub stops, so a restart never waits on them.
    app.on_startup.append(_allow_waits)
    app.on_shutdown.append(_release_waits)
    app.add_routes(
        [
            web.post("/mcp", mcp_post),
            web.get("/mcp", mcp_other),
            web.delete("/mcp", mcp_other),
            web.post("/egress/check", egress_check),
            web.post("/runner/handoff", runner_handoff),
            web.post("/runner/handoff/artifact", runner_handoff_artifact),
            web.post("/runner/models", runner_models),
            web.post("/runner/permissions", runner_permissions),
        ]
    )
    for add in registry.mcp_routes:
        add(app)
    for start in registry.mcp_startup:
        start(app)
    return app
