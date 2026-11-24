"""MCP server over the notes library (read-only) and the agent message board, for Claude connectors and agents.

This is a separate aiohttp app inside the hub process. It listens only on
STUDY_HUB_MCP_BIND:STUDY_HUB_MCP_PORT (127.0.0.1:8811), and Tailscale Funnel
publishes that port. It serves the MCP endpoint (/mcp, Streamable HTTP,
stateless, JSON responses) and the OAuth endpoints in oauth.py, and nothing
else from the hub. /mcp accepts an OAuth access token (Claude's hosted apps) or
a static per-agent API token (api_tokens.py). Sliding-window rate limits apply
per client IP (all paths, stricter on the OAuth endpoints) and per token (/mcp).
Write tools (McpTool.scope, e.g. posting to the agent board) need that scope on an
API token and a private door (tailnet `tailscale serve` or loopback), never Funnel.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

from aiohttp import web

from study_hub.api_tokens import token_scopes
from study_hub.board import BoardStore
from study_hub.config import Config
from study_hub.db import Database
from study_hub.mcp_audit import AuditLog
from study_hub.mcp_tools import McpTool, ToolContext, load_tools
from study_hub.notes import NotesStore
from study_hub.oauth import OAUTH, OAuthServer, add_oauth_routes
from study_hub.ratelimit import SlidingWindowLimiter, client_ip, too_many

log = logging.getLogger("study_hub.mcp")

NOTES_STORE = web.AppKey("mcp_notes", NotesStore)
BOARD_STORE = web.AppKey("mcp_board", BoardStore)
PRIVATE_HOSTS = web.AppKey("mcp_private_hosts", frozenset)
WRITE_LIMITER = web.AppKey("mcp_write_limiter", SlidingWindowLimiter)
MCP_TOOLS = web.AppKey("mcp_tools", dict)
AUDIT = web.AppKey("mcp_audit", object)  # AuditLog or None
TOKEN_LIMITER = web.AppKey("mcp_token_limiter", SlidingWindowLimiter)
IP_LIMITER = web.AppKey("mcp_ip_limiter", SlidingWindowLimiter)
AUTH_LIMITER = web.AppKey("mcp_auth_limiter", SlidingWindowLimiter)
MCP_CFG = web.AppKey("mcp_cfg", Config)
AUTH_PATHS = frozenset({"/register", "/token", "/authorize"})
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "study-hub-notes", "title": "Study Hub notes", "version": "0.1.0"}
INSTRUCTIONS = (
    "Study Hub notes is a library of original files (PDF, Word, PowerPoint, Excel, images, HTML, Markdown, "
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
    "Cite the note path and the page or slide. Ground answers in the notes.\n\n"
    "B2T research (Jak's brain-to-text project on homebox): list_runs, get_run_summary, compare_runs, get_registry "
    "and train_status read benchmark results and models; list_jobs, get_job, job_log and gpu_status show the job "
    "queue and GPU. They return aggregate metrics and configs only, never sentence text. homebox_status is a "
    "one-call health check of the machine and its services.\n\n"
    "Agent message board: Jak monitors a board in Study Hub (/board) where agents leave status updates, "
    "findings, handoffs, and questions. At the start of a session call read_board (filter by channel or since) "
    "for handoffs in your area; when you finish a chunk of work, hand off, or need Jak, post_to_board "
    "(posting needs a board:write token and the tailnet door). Never post human-subject neural data, "
    "secrets, or B2T test sentences."
)


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ----------------------------------------------------------------- JSON-RPC


def write_denied(app: web.Application, tool: McpTool, who: str, private: bool) -> str | None:
    """Why this caller may not use a scoped (write) tool here, or None if it may."""
    if tool.scope is None:
        return None
    if not private:
        return (
            f"{tool.name} works only through the tailnet door (not the public Funnel URL). "
            "Reading the board works here."
        )
    if not who.startswith("api:") or tool.scope not in token_scopes(app[OAUTH].db, who[4:]):
        return f"{tool.name} needs the {tool.scope} scope on your agent token (study-hub-admin mcp-token grant)."
    return None


async def dispatch(app: web.Application, method: str, params: dict, who: str = "-", private: bool = False) -> dict:
    door = "private" if private else "public"  # ToolContext.door, for private_only tools
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        tools = [t for t in app[MCP_TOOLS].values() if private or not t.private_only]
        return {"tools": [t.spec() for t in tools if write_denied(app, t, who, private) is None]}
    if method == "tools/call":
        name = params.get("name")
        tool: McpTool | None = app[MCP_TOOLS].get(name)
        if tool is None or (tool.private_only and door != "private"):
            raise RpcError(-32602, f"Unknown tool: {name}")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise RpcError(-32602, "arguments must be an object")
        denied = write_denied(app, tool, who, private)
        if denied is not None:
            log.info("mcp tool %s by %s: refused (%s)", name, who, "public door" if not private else "scope")
            return {"content": [{"type": "text", "text": denied}], "isError": True}
        if not tool.read_only:
            retry = app[WRITE_LIMITER].hit(who)
            if retry is not None:
                log.warning("rate limited writes by %s", who)
                return {"content": [{"type": "text", "text": f"Too many writes; retry in {max(1, round(retry))} s."}], "isError": True}
        # The main log gets the tool, caller, outcome and duration only. Arguments (search
        # terms, note paths) go to the opt-in audit file, never to this log.
        started = time.monotonic()
        ctx = ToolContext(notes=app[NOTES_STORE], caller=who, board=app[BOARD_STORE], door=door, cfg=app[MCP_CFG])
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
                audit.record, caller=who, tool=name, args=args, status=status,
                duration_ms=elapsed_ms, results=ctx.meta.get("results"),
            )
        return {"content": [{"type": "text", "text": text}], "isError": is_error}
    raise RpcError(-32601, f"Method not found: {method}")


def rpc_error(msg_id, code: int, message: str, status: int = 200) -> web.Response:
    body = {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}
    return web.json_response(body, status=status)


async def mcp_post(request: web.Request) -> web.Response:
    server = request.app[OAUTH]
    who = server.bearer_identity(request)
    if who is None:
        return server.unauthorized(request)
    retry = request.app[TOKEN_LIMITER].hit(who)
    if retry is not None:
        log.warning("rate limited %s on /mcp", who)
        return too_many(retry, "requests for this token")
    origin = request.headers.get("Origin")
    if origin and origin != server.issuer:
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
        result = await dispatch(request.app, str(message["method"]), params, who, is_private_door(request))
    except RpcError as exc:
        return rpc_error(message["id"], exc.code, exc.message)
    return web.json_response({"jsonrpc": "2.0", "id": message["id"], "result": result})


def is_private_door(request: web.Request) -> bool:
    """True for the tailnet/loopback doors. The guard middleware already refuses Funnel
    traffic on those hosts; the header check here is belt and braces."""
    return request.host.lower() in request.app[PRIVATE_HOSTS] and not request.headers.get("Tailscale-Funnel-Request")


async def mcp_other(request: web.Request) -> web.Response:
    server = request.app[OAUTH]
    if not server.check_bearer(request):
        return server.unauthorized(request)
    # Stateless server: no server-to-client SSE stream and no sessions to delete.
    return web.Response(status=405, headers={"Allow": "POST"})


# ----------------------------------------------------------------- app


PUBLIC_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "form-action 'self' https://claude.ai; base-uri 'none'; frame-ancestors 'none'"
)


def make_mcp_app(cfg: Config, db: Database, notes: NotesStore, board: BoardStore | None = None) -> web.Application:
    if not cfg.mcp_enabled:
        raise ValueError("MCP needs STUDY_HUB_MCP_PUBLIC_URL and STUDY_HUB_MCP_OWNER_LOGIN")
    public_host = urlparse(cfg.mcp_public_url).netloc.lower()
    # Extra hosts are private doors (tailnet-only `tailscale serve`, loopback for agents on
    # homebox). They serve /mcp only, with the same bearer tokens; OAuth stays on the public host.
    private_hosts = frozenset(h.lower() for h in cfg.mcp_extra_hosts) - {public_host}

    @web.middleware
    async def guard(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        # Tailscale serve/funnel passes the public Host through. Anything else
        # (a DNS-rebound browser, a stray local client) is refused, which also
        # keeps forged identity headers from reaching /authorize.
        host = request.host.lower()
        if host != public_host:
            if host not in private_hosts:
                raise web.HTTPForbidden(text="unknown host")
            if request.path != "/mcp" or request.headers.get("Tailscale-Funnel-Request"):
                # Funnel (public internet) traffic cannot use a private door by forging Host.
                raise web.HTTPNotFound(text="not found")
        ip = client_ip(request)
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
    app[OAUTH] = OAuthServer(db, cfg.mcp_public_url, cfg.mcp_owner_login)
    app[NOTES_STORE] = notes
    app[BOARD_STORE] = board or BoardStore(db)
    app[PRIVATE_HOSTS] = private_hosts
    app[WRITE_LIMITER] = SlidingWindowLimiter(cfg.board_rate_posts_per_min)
    app[MCP_CFG] = cfg
    app[MCP_TOOLS] = load_tools()
    app[AUDIT] = AuditLog(cfg.mcp_audit_log, cfg.mcp_audit_max_bytes) if cfg.mcp_audit_log else None
    app[TOKEN_LIMITER] = SlidingWindowLimiter(cfg.mcp_rate_token_per_min)
    app[IP_LIMITER] = SlidingWindowLimiter(cfg.mcp_rate_ip_per_min)
    app[AUTH_LIMITER] = SlidingWindowLimiter(cfg.mcp_rate_auth_per_min)
    add_oauth_routes(app)
    app.add_routes(
        [
            web.post("/mcp", mcp_post),
            web.get("/mcp", mcp_other),
            web.delete("/mcp", mcp_other),
        ]
    )
    return app
