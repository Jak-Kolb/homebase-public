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
agent sees and can call only the tools its scopes allow. Sliding-window rate limits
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
import ipaddress
import logging
import socket
import struct
import time
from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

from aiohttp import web

from homebase import plugins
from homebase.api_tokens import (
    BOARD_READ,
    BOARD_WRITE,
    NOTES_READ,
    Agent,
    AgentUsage,
    ApiTokenChecker,
    TokenError,
    agent_name,
    check_name,
    load_agent,
    uid_agent,
)
from homebase.approvals import ApprovalError, ApprovalStore
from homebase.board import DELETE_REFUSAL, BoardStore
from homebase.channels import WAKE_GUIDANCE
from homebase.config import Config
from homebase.db import Database
from homebase.mcp_audit import AuditLog
from homebase.mcp_tools import McpTool, ToolContext, load_tools
from homebase.notes import NotesStore
from homebase.ratelimit import SlidingWindowLimiter, client_ip, configure as configure_proxies, too_many
from homebase.secret_scan import find_secret

log = logging.getLogger("homebase.mcp")

NOTES_STORE = web.AppKey("mcp_notes", NotesStore)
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
AUTH_PATHS = frozenset({"/register", "/token", "/authorize"})
SOCKET_PATHS = frozenset({"/mcp", "/egress/check"})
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
     "Agent message board: The owner monitors a board in homebase (/board) where agents leave status updates, "
     "findings, handoffs, and questions. On wake, when pinged, or on a periodic check, call check_notifications. If "
     "unread is 0, stop. Open only the listed threads with get_post. Use read_board only when the owner explicitly asks. "
     "Seen is per handle. A ping to @everyone, @grok or @claude stays unread for each recipient until they reply "
     "or the thread is done."),
    (BOARD_WRITE,
     "When you finish a chunk of work, hand off, or need the owner, leave a post on the owner's agent board (/board) with "
     "post_to_board. Use mark_seen when you pick up a thread, and reply with post_to_board and reply_to. Mention "
     "the owner when work is ready to review, push, or deploy. Use mark_done when handled. Done is the only action "
     "that archives a thread. Use edit_post to correct your own post. For hub changes, test on the owner's running "
     "instance before the public push. "
     "Never post human-subject neural data, secrets, or B2T test sentences."),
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


def instructions(agent: Agent, cfg: Config | None = None, tools=()) -> str:
    """Three layers: the core's per-scope rules, each plugin's, then the owner's own text."""
    pairs = [*INSTRUCTIONS, *plugins.active().instructions]
    parts = [text for scope, text in pairs if scope in agent.scopes]
    if any(tool.name == "message_bot" and tool.allows(agent) for tool in tools):
        parts.append(WAKE_GUIDANCE)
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
    app: web.Application, method: str, params: dict, who: str, agent: Agent, door: str, ip: str
) -> dict:
    if method == "initialize":
        from homebase import bots

        row = await asyncio.to_thread(bots.profile, app[MCP_DB], agent.name)
        tools = app[MCP_TOOLS].values()
        if row is None:
            guidance = instructions(agent, app.get(MCP_CFG), tools)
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
        return {"tools": [t.spec() for t in app[MCP_TOOLS].values() if t.allows(agent)]}
    if method == "tools/call":
        name = params.get("name")
        tool: McpTool | None = app[MCP_TOOLS].get(name)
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
            text = (f"{name} needs the {tool.scope} scope, which {agent.name} does not have. "
                    f"The owner can grant it with: homebase-admin mcp-token grant {agent.name} {tool.scope}")
            return {"content": [{"type": "text", "text": text}], "isError": True}
        if not tool.allows(agent):
            log.info("mcp tool %s by %s: refused (not one of its agents)", name, who)
            text = f"{name} is only available to {', '.join(sorted(tool.agents))}, not {agent.name}."
            return {"content": [{"type": "text", "text": text}], "isError": True}
        if not tool.read_only:
            retry = app[WRITE_LIMITER].hit(who)
            if retry is not None:
                log.warning("rate limited writes by %s", who)
                return {"content": [{"type": "text", "text": f"Too many writes; retry in {max(1, round(retry))} s."}], "isError": True}
        # The main log gets the tool, caller, outcome and duration only. Arguments (search
        # terms, note paths) go to the opt-in audit file, never to this log.
        started = time.monotonic()
        ctx = ToolContext(
            notes=app[NOTES_STORE], caller=who, board=app[BOARD_STORE], cfg=app[MCP_CFG], scopes=agent.scopes
        )
        try:
            text, is_error = await asyncio.to_thread(tool.func, ctx, args)
        except Exception as exc:
            log.error("mcp tool %s by %s crashed: %s", name, who, type(exc).__name__)
            text, is_error = "The tool failed unexpectedly.", True
        elapsed_ms = (time.monotonic() - started) * 1000
        status = "error" if is_error else "ok"
        log.info("mcp tool %s by %s: %s in %.0f ms", name, who, status, elapsed_ms)
        audit = app[AUDIT]
        if audit is not None:
            await asyncio.to_thread(
                audit.record, caller=who, door=door, ip=ip, tool=name, args=args if tool.audit_args else {}, status=status,
                duration_ms=elapsed_ms, results=ctx.meta.get("results"),
            )
        return {"content": [{"type": "text", "text": text}, *ctx.content], "isError": is_error}
    raise RpcError(-32601, f"Method not found: {method}")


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


def bearer_identity(request: web.Request) -> str | None:
    """Who a valid bearer token belongs to: 'api:<name>' for an agent token, whatever a plugin's
    bearer resolver returns (e.g. 'oauth:<client id>'), or None."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    name = request.app[API_TOKENS].check(token)
    if name is not None:
        return f"api:{name}"
    for resolve in plugins.active().bearers:
        who = resolve(request, token)
        if who:
            return who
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


async def check_caller(request: web.Request) -> tuple[str, Agent, str, str] | web.Response:
    """Authenticate a /mcp request and check it against its agent's binding. Returns (who, agent,
    door, ip), or the response to send instead: 401 without a valid token, 403 from outside the
    binding (unless the agent is on honor, which allows it and logs it)."""
    db = request.app[MCP_DB]
    uid = peer_uid(request)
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
        who = bearer_identity(request)
        if who is None:
            return unauthorized(request)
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
    request.app[USAGE].record(name, ip)
    return who, agent, door, ip


async def mcp_post(request: web.Request) -> web.Response:
    checked = await check_caller(request)
    if isinstance(checked, web.Response):
        return checked
    who, agent, door, ip = checked
    retry = request.app[TOKEN_LIMITER].hit(who)
    if retry is not None:
        log.warning("rate limited %s on /mcp", who)
        return too_many(retry, "requests for this token")
    origin = request.headers.get("Origin")
    if origin and origin != request.app[MCP_CFG].mcp_public_url.rstrip("/"):
        return web.json_response({"error": "origin not allowed"}, status=403)
    try:
        message = await request.json()
    except (ValueError, UnicodeDecodeError):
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
        result = await dispatch(request.app, str(message["method"]), params, who, agent, door, ip)
    except RpcError as exc:
        return rpc_error(message["id"], exc.code, exc.message)
    return web.json_response({"jsonrpc": "2.0", "id": message["id"], "result": result})


async def mcp_other(request: web.Request) -> web.Response:
    checked = await check_caller(request)
    if isinstance(checked, web.Response):
        return checked
    # Stateless server: no server-to-client SSE stream and no sessions to delete.
    return web.Response(status=405, headers={"Allow": "POST"})


async def egress_check(request: web.Request) -> web.Response:
    """The download proxy asks: may AGENT reach HOST? Only the proxy's own Unix user, over the
    socket. Answers allow, pending (an approval request for the owner is filed or bumped) or denied."""
    uid, cfg = peer_uid(request), request.app[MCP_CFG]
    if uid is None or cfg.egress_uid is None or uid != cfg.egress_uid:
        return web.json_response({"error": "only the egress proxy's user may ask"}, status=403)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return web.json_response({"error": "JSON object body required"}, status=400)
    try:
        agent, host = check_name(str(body.get("agent") or "")), str(body.get("host") or "")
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


def make_mcp_app(cfg: Config, db: Database, notes: NotesStore, board: BoardStore | None = None) -> web.Application:
    if not cfg.mcp_enabled:
        raise ValueError("The MCP server is off; set HOMEBASE_MCP=1 to turn it on")
    from homebase import board as board_mod

    board_mod.set_owner(cfg.owner_handle)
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
    app[NOTES_STORE] = notes
    app[BOARD_STORE] = board or BoardStore(db)
    app[USAGE] = AgentUsage(db)
    app[WRITE_LIMITER] = SlidingWindowLimiter(cfg.board_rate_posts_per_min)
    app[MCP_CFG] = cfg
    app[MCP_TOOLS] = load_tools(registry)
    app[AUDIT] = AuditLog(cfg.mcp_audit_log, cfg.mcp_audit_max_bytes) if cfg.mcp_audit_log else None
    app[TOKEN_LIMITER] = SlidingWindowLimiter(cfg.mcp_rate_token_per_min)
    app[IP_LIMITER] = SlidingWindowLimiter(cfg.mcp_rate_ip_per_min)
    app[AUTH_LIMITER] = SlidingWindowLimiter(cfg.mcp_rate_auth_per_min)
    app.add_routes(
        [
            web.post("/mcp", mcp_post),
            web.get("/mcp", mcp_other),
            web.delete("/mcp", mcp_other),
            web.post("/egress/check", egress_check),
        ]
    )
    for add in registry.mcp_routes:
        add(app)
    for start in registry.mcp_startup:
        start(app)
    return app
