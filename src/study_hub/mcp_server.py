"""Read-only MCP server over the notes library, for Claude custom connectors.

This is a separate aiohttp app inside the hub process. It listens only on
STUDY_HUB_MCP_BIND:STUDY_HUB_MCP_PORT (127.0.0.1:8811), and Tailscale Funnel
publishes that port. It serves the MCP endpoint (/mcp, Streamable HTTP,
stateless, JSON responses) and the OAuth endpoints in oauth.py, and nothing
else from the hub.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

from aiohttp import web

from study_hub.config import Config
from study_hub.db import Database
from study_hub.notes import NoteError, NotesStore
from study_hub.oauth import OAUTH, OAuthServer, add_oauth_routes

log = logging.getLogger("study_hub.mcp")

NOTES_STORE = web.AppKey("mcp_notes", NotesStore)
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_NOTE_CHARS = 100_000
SERVER_INFO = {"name": "study-hub-notes", "title": "Study Hub notes", "version": "0.1.0"}
INSTRUCTIONS = (
    "Study notes library: markdown, text, and PDF notes organized by subject (courses, paper collections). "
    "To teach or quiz: call list_subjects to see what exists, search_notes to find relevant passages, and "
    "get_note to read a whole note. Ground explanations and quiz questions in the notes, and say which note "
    "they came from."
)
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
TOOLS = [
    {
        "name": "list_subjects",
        "title": "List subjects and notes",
        "description": (
            "List every subject in the notes library with the notes in each (path, title, type). "
            "Use it to see what material exists before searching or reading."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": READ_ONLY,
    },
    {
        "name": "search_notes",
        "title": "Search notes",
        "description": (
            "Keyword search (BM25) across all notes. Returns the best-matching passages with the note path "
            "and the heading or PDF page they come from. Use specific terms: names, concepts, acronyms."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords to search for."},
                "subject": {"type": "string", "description": "Optional subject name from list_subjects."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "get_note",
        "title": "Read a note",
        "description": (
            "Read one note in full by its path, as returned by list_subjects or search_notes. "
            "PDFs come back as extracted text with page markers."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Note path, e.g. 'SCI 101/lecture-03.md'."}},
            "required": ["path"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY,
    },
]


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ----------------------------------------------------------------- tools


def tool_list_subjects(store: NotesStore, args: dict) -> tuple[str, bool]:
    groups: dict[str, list] = {name: [] for name in store.subjects()}
    notes = store.notes()
    for note in notes:
        groups.setdefault(note.subject, []).append(note)
    if not groups:
        return "The notes library is empty. Notes are added on the Study Hub notes page.", False
    lines = [f"Notes library: {len(groups)} subjects, {len(notes)} notes.", ""]
    for subject, items in groups.items():
        lines.append(f"## {subject} ({len(items)} note{'' if len(items) == 1 else 's'})")
        lines.extend(f"- {n.path} | {n.title} | {n.kind}" for n in items)
        lines.append("")
    return "\n".join(lines).strip(), False


def tool_search_notes(store: NotesStore, args: dict) -> tuple[str, bool]:
    query = str(args.get("query") or "").strip()
    if not query:
        return "query is required.", True
    subject = str(args.get("subject") or "").strip() or None
    try:
        limit = max(1, min(20, int(args.get("limit") or 8)))
    except (TypeError, ValueError):
        limit = 8
    subjects = store.subjects()
    if subject and subject.lower() not in {s.lower() for s in subjects}:
        return f'No subject named "{subject}". Subjects: {", ".join(subjects) or "none yet"}.', True
    scope = f" in {subject}" if subject else ""
    hits = store.search(query, subject, limit)
    if not hits:
        return f'No passages matched "{query}"{scope}. Try other keywords, or call list_subjects to browse.', False
    parts = [f'{len(hits)} passage{"" if len(hits) == 1 else "s"} for "{query}"{scope}:']
    for i, hit in enumerate(hits, 1):
        s = hit.section
        where = f" > {s.where}" if s.where else ""
        parts.append(f"[{i}] {s.path}{where} (score {hit.score:.1f})\n{s.text}")
    return "\n\n".join(parts), False


def tool_get_note(store: NotesStore, args: dict) -> tuple[str, bool]:
    path = str(args.get("path") or "")
    try:
        info = store.info(path)
        text = store.text(path)
    except NoteError as exc:
        return f"{exc} Use list_subjects or search_notes to find note paths.", True
    if len(text) > MAX_NOTE_CHARS:
        text = (
            text[:MAX_NOTE_CHARS]
            + f"\n\n[Truncated at {MAX_NOTE_CHARS:,} of {len(text):,} characters. "
            "Use search_notes to find later parts.]"
        )
    return f"# {info.title}\nPath: {info.path} | Subject: {info.subject} | Type: {info.kind}\n\n{text}", False


TOOL_FUNCS: dict[str, Callable[[NotesStore, dict], tuple[str, bool]]] = {
    "list_subjects": tool_list_subjects,
    "search_notes": tool_search_notes,
    "get_note": tool_get_note,
}


# ----------------------------------------------------------------- JSON-RPC


async def dispatch(app: web.Application, method: str, params: dict) -> dict:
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
        return {"tools": TOOLS}
    if method == "tools/call":
        name = params.get("name")
        func = TOOL_FUNCS.get(name)
        if func is None:
            raise RpcError(-32602, f"Unknown tool: {name}")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise RpcError(-32602, "arguments must be an object")
        log.info("mcp tool %s %s", name, json.dumps(args)[:200])
        text, is_error = await asyncio.to_thread(func, app[NOTES_STORE], args)
        return {"content": [{"type": "text", "text": text}], "isError": is_error}
    raise RpcError(-32601, f"Method not found: {method}")


def rpc_error(msg_id, code: int, message: str, status: int = 200) -> web.Response:
    body = {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}
    return web.json_response(body, status=status)


async def mcp_post(request: web.Request) -> web.Response:
    server = request.app[OAUTH]
    if not server.check_bearer(request):
        return server.unauthorized(request)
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
        result = await dispatch(request.app, str(message["method"]), params)
    except RpcError as exc:
        return rpc_error(message["id"], exc.code, exc.message)
    return web.json_response({"jsonrpc": "2.0", "id": message["id"], "result": result})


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


def make_mcp_app(cfg: Config, db: Database, notes: NotesStore) -> web.Application:
    if not cfg.mcp_enabled:
        raise ValueError("MCP needs STUDY_HUB_MCP_PUBLIC_URL and STUDY_HUB_MCP_OWNER_LOGIN")
    public_host = urlparse(cfg.mcp_public_url).netloc.lower()

    @web.middleware
    async def guard(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        # Tailscale serve/funnel passes the public Host through. Anything else
        # (a DNS-rebound browser, a stray local client) is refused, which also
        # keeps forged identity headers from reaching /authorize.
        if request.host.lower() != public_host:
            raise web.HTTPForbidden(text="unknown host")
        response = await handler(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("Content-Security-Policy", PUBLIC_CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    app = web.Application(middlewares=[guard])
    app[OAUTH] = OAuthServer(db, cfg.mcp_public_url, cfg.mcp_owner_login)
    app[NOTES_STORE] = notes
    add_oauth_routes(app)
    app.add_routes(
        [
            web.post("/mcp", mcp_post),
            web.get("/mcp", mcp_other),
            web.delete("/mcp", mcp_other),
        ]
    )
    return app
