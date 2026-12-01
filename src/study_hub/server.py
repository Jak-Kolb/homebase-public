"""Study Hub HTTP server: auth, home page, static tools, and chat."""

from __future__ import annotations

import json
import asyncio
import logging
import os
import signal
import ssl
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import quote, urlparse

from aiohttp import web

from study_hub.annotations import AnnotationError, AnnotationStore
from study_hub.approvals import ApprovalError, ApprovalStore
from study_hub import approverd_client, board_images
from study_hub.auth import Auth, AuthError, User
from study_hub.board import JAK, MAX_BODY_BYTES, BoardError, BoardStore
from study_hub.mentions import mentionables
from study_hub.chat import (
    close_chat,
    delete_history,
    fetch_api_models,
    forget_api_settings,
    get_history,
    load_api_settings,
    post_chat,
    public_api_settings,
    save_api_settings_request,
    setup_chat,
)
from study_hub.config import COOKIE_NAME, Config
from study_hub.proxy_protocol import ProxyProtocolTLSSite
from study_hub.ratelimit import PathOnlyAccessLogger
from study_hub.db import Database
from study_hub.notes import (
    NoteError,
    NotesStore,
    content_disposition,
    content_type,
    kind_of,
)
from study_hub.static_tool import get_store, put_store, send_static_file
from study_hub.tools import ChatConfig, Tool, ToolContext, get_tool, load_tools, resolve_callable

log = logging.getLogger("study_hub")

CFG = web.AppKey("cfg", Config)
DB = web.AppKey("db", Database)
AUTH = web.AppKey("auth", Auth)
TOOLS = web.AppKey("tools", list)
NOTES = web.AppKey("notes", NotesStore)
BOARD = web.AppKey("board", BoardStore)
ANNOTATIONS = web.AppKey("annotations", AnnotationStore)
APPROVALS = web.AppKey("approvals", ApprovalStore)
REQ_USER = web.RequestKey("user", User | None)
STATIC_DIR = Path(__file__).resolve().parents[2] / "static"
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_NOTE_TEXT_BYTES = 4 * 1024 * 1024
def current_user(request: web.Request) -> User | None:
    return request.get(REQ_USER)


def require_user(request: web.Request) -> User:
    user = current_user(request)
    if user is None:
        raise web.HTTPUnauthorized(text=json.dumps({"error": "login required"}), content_type="application/json")
    return user


def require_admin(request: web.Request) -> User:
    user = require_user(request)
    if not user.is_admin:
        raise web.HTTPForbidden(text=json.dumps({"error": "admin only"}), content_type="application/json")
    return user


def require_materials(request: web.Request) -> User:
    """Reading the Materials page: the admin, or a user granted it (study-hub-admin materials)."""
    user = require_user(request)
    if not user.can_read_materials:
        raise web.HTTPForbidden(text=json.dumps({"error": "no access to Materials"}), content_type="application/json")
    return user


def materials_nav(user: User | None) -> str:
    if user is None or not user.can_read_materials:
        return ""
    if not user.is_admin:
        return "<a class='materials' href='/notes'>Materials</a>"
    return (
        "<a class='materials' href='/notes'>Materials</a> <a class='materials' href='/board'>Board</a>"
        " <a class='materials' href='/approvals'>Approvals</a>"
    )


def hostname_of(request: web.Request) -> str:
    host = request.host
    if host.startswith("[") and "]" in host:
        return host[1 : host.index("]")]
    return host.rsplit(":", 1)[0]


def origin_ok(request: web.Request) -> bool:
    origin = request.headers.get("Origin")
    if not origin:
        return False
    return origin == f"{request.scheme}://{request.host}"


def host_header_port(request: web.Request) -> int | None:
    host = request.host
    if host.startswith("[") and "]" in host:
        rest = host[host.index("]") + 1 :]
        if rest.startswith(":"):
            try:
                return int(rest[1:])
            except ValueError:
                return None
        return None
    if host.count(":") == 1:
        _, maybe_port = host.rsplit(":", 1)
        if maybe_port.isdigit():
            return int(maybe_port)
    return None


def https_redirect_location(request: web.Request, cfg: Config) -> str | None:
    """Return a 308 Location if this plain-HTTP request should move to HTTPS.

    Redirects are opt-in (cert and key must be configured) and apply only to
    hostnames in cfg.tls_hostnames on the default HTTP port (missing or 80).
    Requests by IP, homebox names, or extra ports such as 8080 stay on HTTP.
    """
    if not cfg.tls_enabled:
        return None
    if request.secure or request.scheme == "https":
        return None
    host = hostname_of(request)
    if host not in cfg.tls_hostnames:
        return None
    port = host_header_port(request)
    if port is not None and port != 80:
        return None
    path = request.rel_url.path_qs
    if not path.startswith("/"):
        path = "/" + path
    return f"https://{host}{path}"


def make_ssl_context(cert: Path, key: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
    return ctx


def tls_listen_host(cfg: Config, http_host: str) -> str:
    """Address for the HTTPS listener; defaults to the HTTP bind host."""
    return cfg.tls_bind or http_host


def safe_next(value: str | None) -> str:
    if not value:
        return "/"
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return "/"
    if not value.startswith("/") or value.startswith("//"):
        return "/"
    return value


def set_session_cookie(response: web.StreamResponse, token: str, cfg: Config, request: web.Request) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        httponly=True,
        samesite="Strict",
        path="/",
        max_age=cfg.session_ttl_sec,
        secure=request.secure,
    )


def clear_session_cookie(response: web.StreamResponse, request: web.Request) -> None:
    response.del_cookie(COOKIE_NAME, path="/", secure=request.secure)


def html_page(template: str) -> str:
    return (STATIC_DIR / template).read_text(encoding="utf-8")


def render(template: str, **ctx: str) -> str:
    text = html_page(template)
    for key, value in ctx.items():
        text = text.replace("{{" + key + "}}", value)
    return text


# --------------------------------------------------------------------------- pages


async def page_home(request: web.Request) -> web.StreamResponse:
    user = current_user(request)
    if user is None:
        raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
    cards: list[str] = []
    for tool in request.app[TOOLS]:
        cards.append(
            "<a class='card' href='/t/{id}/'>"
            "<h2>{name}</h2>"
            "<p>{desc}</p>"
            "<span class='go'>Open →</span>"
            "</a>".format(
                id=_esc(tool.id),
                name=_esc(tool.name),
                desc=_esc(tool.description or "No description."),
            )
        )
    if not cards:
        cards.append("<p class='empty'>No tools registered yet.</p>")
    body = render(
        "home.html",
        username=_esc(user.username),
        admin=" <span class='pill'>admin</span>" if user.is_admin else "",
        materials=materials_nav(user),
        cards="\n".join(cards),
    )
    return web.Response(text=body, content_type="text/html")


async def page_login(request: web.Request) -> web.Response:
    if current_user(request) is not None:
        raise web.HTTPFound(safe_next(request.query.get("next")))
    body = render(
        "login.html",
        next=_esc(safe_next(request.query.get("next"))),
        error="",
        error_hidden="hidden",
    )
    return web.Response(text=body, content_type="text/html")


# --------------------------------------------------------------------------- API


async def _read_creds(request: web.Request) -> tuple[str, str]:
    if request.content_type == "application/json":
        body = await request.json()
        return str(body.get("username") or ""), str(body.get("pin") or "")
    data = await request.post()
    return str(data.get("username") or ""), str(data.get("pin") or "")


def _wants_html(request: web.Request) -> bool:
    return request.content_type != "application/json"


async def api_signup(request: web.Request) -> web.StreamResponse:
    username, pin = await _read_creds(request)
    try:
        user = await _to_thread(request.app[AUTH].signup, username, pin)
        token = request.app[AUTH].create_session(user.id)
    except AuthError as exc:
        return _auth_error(request, exc)
    return _auth_ok(request, user, token, created=True)


async def api_login(request: web.Request) -> web.StreamResponse:
    username, pin = await _read_creds(request)
    ip = request.remote or "unknown"
    try:
        user, token = await _to_thread(request.app[AUTH].login, username, pin, ip)
    except AuthError as exc:
        return _auth_error(request, exc)
    return _auth_ok(request, user, token, created=False)


def _auth_ok(request: web.Request, user: User, token: str, created: bool) -> web.StreamResponse:
    if _wants_html(request):
        nxt = safe_next((request.query.get("next")))
        # form posts put next in the body; re-read is already consumed, so also check referer query later
        response = web.HTTPFound(nxt)
        set_session_cookie(response, token, request.app[CFG], request)
        raise response
    payload = {"ok": True, "created": created, "user": {"username": user.username, "is_admin": user.is_admin}}
    response = web.json_response(payload, status=201 if created else 200)
    set_session_cookie(response, token, request.app[CFG], request)
    return response


def _auth_error(request: web.Request, exc: AuthError) -> web.StreamResponse:
    if _wants_html(request):
        body = render(
            "login.html",
            next=_esc(safe_next(request.query.get("next"))),
            error=_esc(exc.message),
            error_hidden="",
        )
        return web.Response(text=body, content_type="text/html", status=exc.status)
    return web.json_response({"error": exc.message}, status=exc.status)


async def api_logout(request: web.Request) -> web.StreamResponse:
    request.app[AUTH].delete_session(request.cookies.get(COOKIE_NAME))
    if request.content_type == "application/json" or "application/json" in request.headers.get("Accept", ""):
        response = web.json_response({"ok": True})
    else:
        response = web.HTTPFound("/login")
    clear_session_cookie(response, request)
    if isinstance(response, web.HTTPFound):
        raise response
    return response


async def api_me(request: web.Request) -> web.Response:
    user = require_user(request)
    return web.json_response({"username": user.username, "is_admin": user.is_admin, "id": user.id})


async def api_tools(request: web.Request) -> web.Response:
    require_user(request)
    return web.json_response({"tools": [t.public() for t in request.app[TOOLS]]})


async def api_tool_store_get(request: web.Request) -> web.Response:
    user = require_user(request)
    tool = _require_tool(request)
    keys = get_store(request.app[DB], user.id, tool.id)
    return web.json_response({"keys": keys})


async def api_tool_store_put(request: web.Request) -> web.Response:
    user = require_user(request)
    tool = _require_tool(request)
    body = await request.json()
    keys = body.get("keys")
    if not isinstance(keys, dict):
        raise web.HTTPBadRequest(text=json.dumps({"error": "keys object required"}), content_type="application/json")
    try:
        put_store(request.app[DB], user.id, tool.id, {str(k): str(v) for k, v in keys.items()})
    except ValueError as exc:
        raise web.HTTPBadRequest(text=json.dumps({"error": str(exc)}), content_type="application/json") from exc
    return web.json_response({"ok": True})


# The Ask/Tutor panel on the Materials (/notes) page. It is not a tool on the home page;
# it exists only for the admin account, which owns the notes library.
NOTES_CHAT_ID = "notes"
NOTES_CHAT_PROMPT = (
    "You are the study assistant on Jak's Materials page, where his notes library lives. Help "
    "him understand, review, and connect what is in his notes, and quiz him when he asks."
)


def notes_chat_tool(cfg: Config) -> Tool:
    return Tool(
        id=NOTES_CHAT_ID,
        name="Materials",
        description="Ask about or get quizzed on your notes.",
        kind="builtin",
        directory=cfg.notes_root,
        chat=ChatConfig(
            system_prompt=NOTES_CHAT_PROMPT,
            history_limit=40,
            reasoning_effort="medium",
            widget=True,
        ),
    )


def _require_chat_tool(request: web.Request, user: User) -> Tool:
    if request.match_info["tool_id"] == NOTES_CHAT_ID and get_tool(request.app[TOOLS], NOTES_CHAT_ID) is None:
        if not user.can_read_materials:
            raise web.HTTPNotFound(text=json.dumps({"error": "unknown tool"}), content_type="application/json")
        return notes_chat_tool(request.app[CFG])
    return _require_tool(request)


async def api_chat(request: web.Request) -> web.StreamResponse:
    user = require_user(request)
    tool = _require_chat_tool(request, user)
    return await post_chat(request, user, tool, request.app[DB], request.app[CFG])


async def api_chat_history(request: web.Request) -> web.Response:
    user = require_user(request)
    tool = _require_chat_tool(request, user)
    return await get_history(request, user, tool, request.app[DB], request.app[CFG])


async def api_chat_clear(request: web.Request) -> web.Response:
    user = require_user(request)
    tool = _require_chat_tool(request, user)
    return await delete_history(request, user, tool, request.app[DB])


async def api_chat_api_settings(request: web.Request) -> web.Response:
    require_admin(request)
    return web.json_response(public_api_settings(request.app[CFG]))


async def api_chat_api_settings_save(request: web.Request) -> web.Response:
    require_admin(request)
    return await save_api_settings_request(request, request.app[CFG])


async def api_chat_api_settings_forget(request: web.Request) -> web.Response:
    require_admin(request)
    cfg = request.app[CFG]
    forget_api_settings(cfg)
    return web.json_response(public_api_settings(cfg))


async def api_chat_api_models(request: web.Request) -> web.Response:
    require_admin(request)
    cfg = request.app[CFG]
    saved = load_api_settings(cfg)
    if not saved:
        raise web.HTTPConflict(text="Add an API key first.")
    models = await fetch_api_models(request.app, cfg, saved["provider"], saved["api_key"])
    return web.json_response({"models": models})


async def api_health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "service": "study-hub"})


# --------------------------------------------------------------------------- notes (admin only)


async def page_notes(request: web.Request) -> web.StreamResponse:
    user = current_user(request)
    if user is None:
        raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
    if not user.can_read_materials:
        raise web.HTTPForbidden(text="Materials is open to the admin and to accounts the admin has added.")
    # Readers get the library, viewer, agent text and tutor; adding, editing and trashing
    # stay with the admin (and are refused server-side for everyone else).
    reader = not user.is_admin
    return web.Response(
        text=render(
            "notes.html",
            username=_esc(user.username),
            materials=materials_nav(user),
            role_pill="" if reader else "<span class=\"pill\">admin</span>",
            body_class="reader" if reader else "",
            add_hidden="hidden" if reader else "",
        ),
        content_type="text/html",
    )


def _note_error(exc: NoteError) -> web.Response:
    return web.json_response({"error": str(exc)}, status=400)


async def _read_capped(request: web.Request, limit: int) -> bytes:
    data = bytearray()
    async for chunk in request.content.iter_chunked(64 * 1024):
        data.extend(chunk)
        if len(data) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(data))
    return bytes(data)


async def api_notes_list(request: web.Request) -> web.Response:
    require_materials(request)
    store = request.app[NOTES]
    subjects, notes = await asyncio.to_thread(lambda: (store.subjects(), store.notes()))
    groups: dict[str, list[dict]] = {name: [] for name in subjects}
    for note in notes:
        groups.setdefault(note.subject, []).append(note.public())
    return web.json_response({"subjects": [{"name": k, "notes": v} for k, v in groups.items()]})


async def api_notes_search(request: web.Request) -> web.Response:
    require_materials(request)
    query = request.query.get("q", "")
    subject = request.query.get("subject") or None
    hits = await asyncio.to_thread(request.app[NOTES].search, query, subject, 20)
    return web.json_response(
        {
            "hits": [
                {
                    "path": h.section.path,
                    "subject": h.section.subject,
                    "title": h.section.title,
                    "where": h.section.where,
                    "text": h.section.text,
                    "score": round(h.score, 2),
                }
                for h in hits
            ]
        }
    )


async def api_notes_file_get(request: web.Request) -> web.Response:
    require_materials(request)
    store = request.app[NOTES]
    path = request.query.get("path", "")
    try:
        info = await asyncio.to_thread(store.info, path)
        if info.preview == "pdf" and info.index_status == "indexing":
            text = ""  # the viewer reads the original; don't wait for the agent-text conversion
        else:
            text = await asyncio.to_thread(store.text, path)
        # Which bytes the PDF viewer should ask for. Fixed per page load, so range
        # requests never switch files when a viewing copy finishes mid-read.
        view = None
        if info.kind == "pdf":
            ready = await asyncio.to_thread(store.viewing_copy, info.path, False)
            view = "copy" if ready is not None else "original"
    except NoteError as exc:
        return _note_error(exc)
    return web.json_response({**info.public(), "text": text, "view": view})


async def api_notes_raw(request: web.Request) -> web.StreamResponse:
    require_materials(request)
    try:
        path = request.app[NOTES].resolve(request.query.get("path", ""))
    except NoteError as exc:
        raise web.HTTPNotFound(text=str(exc)) from exc
    if not path.is_file():
        raise web.HTTPNotFound(text="No note at that path.")
    download = request.query.get("download", "").lower() in {"1", "true", "yes"}
    kind = kind_of(path.suffix) or ""
    inline = (not download) and kind in {"pdf", "image", "md", "txt", "code", "json", "csv"}
    headers = {
        "Content-Type": content_type(path),
        "Content-Disposition": content_disposition(path.name, download=not inline),
        "X-Content-Type-Options": "nosniff",
    }
    if kind == "pdf" and inline:
        # Allow the Materials page to embed the PDF in an iframe fallback.
        headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'self'"
        headers["X-Frame-Options"] = "SAMEORIGIN"
        # variant=original pins the original; otherwise use the viewing copy if it is
        # already built (never build it here: that blocked the first page for seconds).
        if request.query.get("variant") != "original":
            store = request.app[NOTES]
            rel = path.relative_to(store.root.resolve()).as_posix()
            view = await asyncio.to_thread(store.viewing_copy, rel, False)
            if view is not None:
                path = view
            else:
                store.enqueue_view(rel)
    else:
        headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
        headers["X-Frame-Options"] = "DENY"
    return web.FileResponse(path, headers=headers)


async def api_notes_file_put(request: web.Request) -> web.Response:
    require_admin(request)
    try:
        body = json.loads(await _read_capped(request, MAX_NOTE_TEXT_BYTES))
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("text"), str):
        return web.json_response({"error": "JSON body with a text field required"}, status=400)
    try:
        info = await asyncio.to_thread(request.app[NOTES].save_text, request.query.get("path", ""), body["text"])
    except NoteError as exc:
        return _note_error(exc)
    return web.json_response({"ok": True, "note": info.public()})


async def api_notes_create_subject(request: web.Request) -> web.Response:
    require_admin(request)
    try:
        body = json.loads(await _read_capped(request, 4096))
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("name"), str):
        return web.json_response({"error": "JSON body with a name field required"}, status=400)
    try:
        name = await asyncio.to_thread(request.app[NOTES].create_subject, body["name"])
    except NoteError as exc:
        return _note_error(exc)
    return web.json_response({"ok": True, "name": name}, status=201)


async def api_notes_upload(request: web.Request) -> web.Response:
    require_admin(request)
    if not request.content_type.startswith("multipart/"):
        return web.json_response({"error": "multipart form required"}, status=400)
    reader = await request.multipart()
    subject, files, total = "", [], 0
    while (part := await reader.next()) is not None:
        if part.name == "subject":
            subject = await part.text()
        elif part.name == "files" and part.filename:
            data = bytearray()
            while chunk := await part.read_chunk(64 * 1024):
                data.extend(chunk)
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise web.HTTPRequestEntityTooLarge(max_size=MAX_UPLOAD_BYTES, actual_size=total)
            files.append((part.filename, bytes(data)))
    if not files:
        return web.json_response({"error": "Choose at least one file."}, status=400)
    store = request.app[NOTES]
    saved, errors = [], []
    for name, data in files:
        try:
            saved.append((await asyncio.to_thread(store.save_upload, subject, name, data)).public())
        except NoteError as exc:
            errors.append(f"{name}: {exc}")
    return web.json_response({"saved": saved, "errors": errors}, status=200 if saved else 400)


async def api_notes_file_delete(request: web.Request) -> web.Response:
    require_admin(request)
    try:
        moved = await asyncio.to_thread(request.app[NOTES].trash, request.query.get("path", ""))
    except NoteError as exc:
        return _note_error(exc)
    return web.json_response({"ok": True, "trashed": moved})


# --------------------------------------------------------------------------- highlights and notes on originals (admin only)


def _annotation_error(exc: AnnotationError) -> web.Response:
    return web.json_response({"error": str(exc)}, status=400)


def _annotation_id(request: web.Request) -> int:
    try:
        return int(request.match_info["ann_id"])
    except ValueError:
        raise web.HTTPNotFound(text=json.dumps({"error": "no such annotation"}), content_type="application/json") from None


async def _annotation_json(request: web.Request) -> dict:
    try:
        body = json.loads(await _read_capped(request, 256 * 1024))
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text=json.dumps({"error": "JSON object body required"}), content_type="application/json")
    return body


async def api_annotations_list(request: web.Request) -> web.Response:
    user = require_materials(request)
    try:
        info = await asyncio.to_thread(request.app[NOTES].info, request.query.get("path", ""))
    except NoteError as exc:
        return _note_error(exc)
    items = await asyncio.to_thread(lambda: request.app[ANNOTATIONS].list(info.path, user_id=user.id))
    return web.json_response({"path": info.path, "annotations": [a.public() for a in items]})


async def api_annotations_create(request: web.Request) -> web.Response:
    user = require_materials(request)
    body = await _annotation_json(request)
    try:
        info = await asyncio.to_thread(request.app[NOTES].info, str(body.get("path") or ""))
        ann = await asyncio.to_thread(
            lambda: request.app[ANNOTATIONS].create(
                info.path, body.get("page"), body.get("kind"), body.get("rects"),
                body.get("color"), body.get("quote"), body.get("note"), user_id=user.id,
            )
        )
    except NoteError as exc:
        return _note_error(exc)
    except AnnotationError as exc:
        return _annotation_error(exc)
    return web.json_response({"ok": True, "annotation": ann.public()}, status=201)


async def api_annotations_update(request: web.Request) -> web.Response:
    user = require_materials(request)
    body = await _annotation_json(request)
    try:
        ann = await asyncio.to_thread(
            lambda: request.app[ANNOTATIONS].update(
                _annotation_id(request), user_id=user.id, color=body.get("color"), note=body.get("note")
            )
        )
    except AnnotationError as exc:
        return _annotation_error(exc)
    return web.json_response({"ok": True, "annotation": ann.public()})


async def api_annotations_delete(request: web.Request) -> web.Response:
    user = require_materials(request)
    if not await asyncio.to_thread(lambda: request.app[ANNOTATIONS].delete(_annotation_id(request), user_id=user.id)):
        return web.json_response({"error": "no such annotation"}, status=404)
    return web.json_response({"ok": True})


# --------------------------------------------------------------------------- agent board (admin only)


async def page_board(request: web.Request) -> web.StreamResponse:
    user = current_user(request)
    if user is None:
        raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
    if not user.is_admin:
        raise web.HTTPForbidden(text="The agent board is open to the admin account only.")
    return web.Response(
        text=render("board.html", username=_esc(user.username), materials=materials_nav(user)),
        content_type="text/html",
    )


def _board_error(exc: BoardError) -> web.Response:
    return web.json_response({"error": str(exc)}, status=400)


async def _board_json(request: web.Request) -> dict:
    try:
        body = json.loads(await _read_capped(request, MAX_BODY_BYTES + 8192))
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text=json.dumps({"error": "JSON object body required"}), content_type="application/json")
    return body


async def api_board_list(request: web.Request) -> web.Response:
    require_admin(request)
    q = request.query
    store = request.app[BOARD]
    try:
        limit = int(q.get("limit") or 100)
        threads, facets = await asyncio.to_thread(
            lambda: (
                store.threads(
                    channel=q.get("channel") or None,
                    status=q.get("status") or None,
                    author=q.get("author") or None,
                    tag=q.get("tag") or None,
                    query=q.get("q") or None,
                    limit=limit,
                ),
                store.facets(),
            )
        )
    except (BoardError, ValueError) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"threads": [t.public() for t in threads], **facets})


async def api_board_mentionables(request: web.Request) -> web.Response:
    """Handles the composer offers after @ (the mentions allowlist); [] when pings are off."""
    require_admin(request)
    return web.json_response(mentionables(request.app[BOARD].mentions))


async def api_board_post(request: web.Request) -> web.Response:
    require_admin(request)
    body = await _board_json(request)
    if "author" in body:  # posts from this page are always Jak's; nobody picks their author
        return _board_error(BoardError("author is set by the server and cannot be supplied."))
    try:
        post = await asyncio.to_thread(
            lambda: request.app[BOARD].post(
                JAK, body.get("channel"), body.get("title"), body.get("body"), body.get("tags"), body.get("reply_to"),
                via="web",
            )
        )
    except BoardError as exc:
        return _board_error(exc)
    return web.json_response({"ok": True, "post": post.public()}, status=201)


def _post_id(request: web.Request) -> int:
    try:
        return int(request.match_info["post_id"])
    except ValueError:
        raise web.HTTPNotFound(text=json.dumps({"error": "no such post"}), content_type="application/json") from None


async def api_board_update(request: web.Request) -> web.Response:
    require_admin(request)
    body = await _board_json(request)
    pinned = body.get("pinned")
    if pinned is not None and not isinstance(pinned, bool):
        return web.json_response({"error": "pinned must be true or false"}, status=400)
    try:
        post = await asyncio.to_thread(request.app[BOARD].update, _post_id(request), status=body.get("status"), pinned=pinned, by=JAK)
    except BoardError as exc:
        return _board_error(exc)
    return web.json_response({"ok": True, "post": post.public()})


async def api_board_delete(request: web.Request) -> web.Response:
    require_admin(request)
    if not await asyncio.to_thread(lambda: request.app[BOARD].delete(_post_id(request), by=JAK)):  # admin = Jak
        return web.json_response({"error": "no such post"}, status=404)
    return web.json_response({"ok": True})


async def api_board_image_upload(request: web.Request) -> web.Response:
    """An image pasted or dropped into a post on /board (raw bytes); the page links it in the markdown."""
    require_admin(request)
    try:
        data = await _read_capped(request, board_images.MAX_UPLOAD_BYTES)
        image_id = await asyncio.to_thread(board_images.add, request.app[DB], data, JAK)
    except web.HTTPRequestEntityTooLarge:
        return web.json_response({"error": f"Images can be up to {board_images.MAX_UPLOAD_BYTES // (1024 * 1024)} MB."}, status=413)
    except board_images.ImageError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "id": image_id, "url": board_images.URL_PREFIX + image_id}, status=201)


async def board_image(request: web.Request) -> web.Response:
    require_admin(request)
    found = await asyncio.to_thread(board_images.get, request.app[DB], request.match_info["image_id"])
    if found is None:
        raise web.HTTPNotFound(text="no such image")
    content_type, data = found
    return web.Response(
        body=data,
        content_type=content_type,
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",  # the id is a hash of the bytes
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Content-Disposition": "inline",
        },
    )


# --------------------------------------------------------------------------- approvals inbox (admin only)


async def page_approvals(request: web.Request) -> web.StreamResponse:
    user = current_user(request)
    if user is None:
        raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
    if not user.is_admin:
        raise web.HTTPForbidden(text="Approvals are open to the admin account only.")
    return web.Response(
        text=render("approvals.html", username=_esc(user.username), materials=materials_nav(user)),
        content_type="text/html",
    )


async def api_approvals_list(request: web.Request) -> web.Response:
    require_admin(request)
    store = request.app[APPROVALS]
    status = request.query.get("status") or None
    items, rules, blocks = await asyncio.to_thread(
        lambda: ([a.public() for a in store.list(status)], store.rules(), [a.public() for a in store.blocks()])
    )
    return web.json_response({"approvals": items, "rules": rules, "blocks": blocks})


async def api_approvals_decide(request: web.Request) -> web.Response:
    require_admin(request)
    body = await _board_json(request)
    try:
        approval = await asyncio.to_thread(
            request.app[APPROVALS].decide,
            int(request.match_info["approval_id"]),
            str(body.get("decision") or ""),
            duration=str(body.get("duration") or "day"),
            everyone=body.get("everyone") is True,
            by=JAK,
        )
    except (ApprovalError, ValueError) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "approval": approval.public()})


async def api_approvals_rule_edit(request: web.Request) -> web.Response:
    require_admin(request)
    body = await _board_json(request)
    try:
        rule = await asyncio.to_thread(
            request.app[APPROVALS].set_rule, str(body.get("host") or ""), str(body.get("agent") or ""),
            str(body.get("duration") or ""), body.get("everyone") is True,
        )
    except ApprovalError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "rule": rule})


async def api_approvals_block_lift(request: web.Request) -> web.Response:
    require_admin(request)
    try:
        gone = await asyncio.to_thread(request.app[APPROVALS].lift_block, int(request.match_info["approval_id"]))
    except ValueError:
        return web.json_response({"error": "bad id"}, status=400)
    return web.json_response({"ok": gone}, status=200 if gone else 404)


async def api_approvals_rule_delete(request: web.Request) -> web.Response:
    require_admin(request)
    try:
        gone = await asyncio.to_thread(
            request.app[APPROVALS].revoke_rule, request.query.get("host", ""), request.query.get("agent", "")
        )
    except ApprovalError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": gone}, status=200 if gone else 404)


# --------------------------------------------------------------------------- agents' proposals (approverd relay)


async def _approverd(request: web.Request, req: dict) -> dict:
    return await asyncio.to_thread(approverd_client.call, request.app[CFG].approverd_socket, req)


async def api_proposals_list(request: web.Request) -> web.Response:
    """Proposals and switches from approverd; available=false (with why) when it isn't running."""
    require_admin(request)
    try:
        listed = await _approverd(request, {"op": "list", "status": request.query.get("status") or None})
        switches = await _approverd(request, {"op": "switches"})
    except approverd_client.Unavailable as exc:
        return web.json_response({"available": False, "error": str(exc), "proposals": [], "switches": []})
    except approverd_client.ApproverdError as exc:
        return web.json_response({"error": str(exc)}, status=502)
    return web.json_response({"available": True, "proposals": listed["proposals"],
                              "switches": switches["switches"], "enrolled": switches["enrolled"]})


async def api_proposals_decide(request: web.Request) -> web.Response:
    """Approve (fingerprint + code; runs the proposal and waits for it) or deny one proposal."""
    require_admin(request)
    body = await _board_json(request)
    try:
        pid = int(request.match_info["proposal_id"])
    except ValueError:
        return web.json_response({"error": "bad proposal id"}, status=400)
    if body.get("decision") == "approve":
        req = {"op": "approve", "id": pid, "fingerprint": str(body.get("fingerprint") or ""),
               "code": str(body.get("code") or "")}
    elif body.get("decision") == "deny":
        req = {"op": "deny", "id": pid, "note": str(body.get("note") or "")}
    else:
        return web.json_response({"error": "decision must be approve or deny"}, status=400)
    try:
        reply = await _approverd(request, req)
    except approverd_client.ApproverdError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "proposal": reply["proposal"]})


async def api_proposals_switch(request: web.Request) -> web.Response:
    """Turn proposals off (no code) or on (code) for all, agent:<name> or kind:<kind>."""
    require_admin(request)
    body = await _board_json(request)
    try:
        reply = await _approverd(request, {"op": "switch", "scope": str(body.get("scope") or "all"),
                                           "on": body.get("on") is True, "code": str(body.get("code") or "")})
    except approverd_client.ApproverdError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, **{k: v for k, v in reply.items() if k != "ok"}})


# --------------------------------------------------------------------------- tools


def _require_tool(request: web.Request) -> Tool:
    tool = get_tool(request.app[TOOLS], request.match_info["tool_id"])
    if tool is None:
        raise web.HTTPNotFound(text=json.dumps({"error": "unknown tool"}), content_type="application/json")
    return tool


async def tool_page(request: web.Request) -> web.StreamResponse:
    user = current_user(request)
    rest = request.match_info.get("rest", "")
    if user is None:
        target = request.rel_url.path_qs
        raise web.HTTPFound("/login?next=" + quote(target, safe=""))
    tool = get_tool(request.app[TOOLS], request.match_info["tool_id"])
    if tool is None:
        raise web.HTTPNotFound(text="Unknown tool")
    if tool.kind == "static":
        if tool.root is None or not tool.root.is_dir():
            raise web.HTTPNotFound(text="This tool's files are not available on this machine.")
        return await send_static_file(request, tool.root, rest, tool.id, user, request.app[DB], tool)
    # app tools without a mounted adapter fall through to a placeholder.
    return web.Response(
        text=render(
            "placeholder.html",
            name=_esc(tool.name),
            description=_esc(tool.description or ""),
            username=_esc(user.username),
            materials=materials_nav(user),
        ),
        content_type="text/html",
    )


# --------------------------------------------------------------------------- helpers


async def _to_thread(fn, *args):
    import asyncio

    return await asyncio.to_thread(fn, *args)


def _esc(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def make_ctx_factory(app: web.Application, tool: Tool) -> Callable[[web.Request], ToolContext]:
    def factory(request: web.Request) -> ToolContext:
        user = current_user(request)
        if user is None:
            raise web.HTTPUnauthorized(text="login required")
        data_dir = app[CFG].user_tool_dir(user.id, tool.id)
        data_dir.mkdir(parents=True, exist_ok=True)
        return ToolContext(tool=tool, user=user, data_dir=data_dir, request=request)

    return factory


def mount_app_tools(app: web.Application) -> None:
    for tool in app[TOOLS]:
        if tool.kind != "app" or not tool.adapter:
            continue
        try:
            mount = resolve_callable(tool, tool.adapter)
        except Exception as exc:
            log.warning("adapter for %s not available (%s); serving placeholder", tool.id, exc)
            continue
        prefix = f"/t/{tool.id}"
        try:
            mount(app, prefix, make_ctx_factory(app, tool))
            log.info("mounted app tool %s at %s", tool.id, prefix)
        except Exception as exc:
            log.warning("adapter for %s failed to mount (%s); serving placeholder", tool.id, exc)


def security_headers(inline_scripts: bool = False) -> dict[str, str]:
    script_src = "script-src 'self' 'unsafe-inline' 'unsafe-eval'; " if inline_scripts else "script-src 'self'; "
    csp = (
        "default-src 'self'; "
        + script_src
        + "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    )
    return {
        "Content-Security-Policy": csp,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
    }


def make_app(config: Config | None = None) -> web.Application:
    cfg = config or Config.from_env()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.data_dir.chmod(0o700)
    cfg.log_dir.mkdir(parents=True, exist_ok=True)

    db = Database(cfg.db_path)
    auth = Auth(db, cfg)
    tools = load_tools(cfg.tools_dir, extra_dirs=cfg.tools_extra_dirs)
    cfg.notes_root.mkdir(parents=True, exist_ok=True)
    notes = NotesStore(cfg.notes_root, cfg.notes_cache_dir, start_worker=True)

    @web.middleware
    async def guard(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        if hostname_of(request) not in cfg.allowed_hosts:
            raise web.HTTPForbidden(text="unknown host")
        redirect_to = https_redirect_location(request, cfg)
        if redirect_to is not None:
            raise web.HTTPPermanentRedirect(location=redirect_to)
        method = request.method.upper()
        upgrade = request.headers.get("Upgrade", "").lower() == "websocket"
        if method not in ("GET", "HEAD", "OPTIONS") or upgrade:
            if not origin_ok(request):
                raise web.HTTPForbidden(text="cross-origin request refused")
        request[REQ_USER] = auth.resolve_session(request.cookies.get(COOKIE_NAME))
        response = await handler(request)
        if not (upgrade or response.prepared):
            # Static files may be cached but are revalidated (ETag/Last-Modified -> 304), so the
            # 1.7 MB pdf.js bundle isn't downloaded again on every Materials visit.
            response.headers.setdefault("Cache-Control", "no-cache" if request.path.startswith("/static/") else "no-store")
            inline = any(
                t.allow_inline_scripts and request.path.startswith(f"/t/{t.id}/")
                for t in tools
            )
            for key, value in security_headers(inline).items():
                response.headers.setdefault(key, value)
        return response

    app = web.Application(middlewares=[guard])
    app[CFG] = cfg
    app[DB] = db
    app[AUTH] = auth
    app[TOOLS] = tools
    app[NOTES] = notes
    app[BOARD] = BoardStore(db)
    app[ANNOTATIONS] = AnnotationStore(db)
    app[APPROVALS] = ApprovalStore(db)
    setup_chat(app, cfg, notes)

    app.add_routes(
        [
            web.get("/", page_home),
            web.get("/login", page_login),
            web.get("/health", api_health),
            web.post("/api/signup", api_signup),
            web.post("/signup", api_signup),
            web.post("/api/login", api_login),
            web.post("/login", api_login),
            web.post("/api/logout", api_logout),
            web.post("/logout", api_logout),
            web.get("/api/me", api_me),
            web.get("/api/tools", api_tools),
            web.get("/api/tools/{tool_id}/store", api_tool_store_get),
            web.put("/api/tools/{tool_id}/store", api_tool_store_put),
            web.get("/api/chat/api-settings", api_chat_api_settings),
            web.put("/api/chat/api-settings", api_chat_api_settings_save),
            web.delete("/api/chat/api-settings", api_chat_api_settings_forget),
            web.get("/api/chat/api-settings/models", api_chat_api_models),
            web.post("/api/chat/{tool_id}", api_chat),
            web.get("/api/chat/{tool_id}/history", api_chat_history),
            web.delete("/api/chat/{tool_id}/history", api_chat_clear),
            web.get("/notes", page_notes),
            web.get("/api/notes", api_notes_list),
            web.post("/api/notes/subjects", api_notes_create_subject),
            web.get("/api/notes/search", api_notes_search),
            web.get("/api/notes/file", api_notes_file_get),
            web.put("/api/notes/file", api_notes_file_put),
            web.delete("/api/notes/file", api_notes_file_delete),
            web.get("/api/notes/raw", api_notes_raw),
            web.post("/api/notes/upload", api_notes_upload),
            web.get("/api/notes/annotations", api_annotations_list),
            web.post("/api/notes/annotations", api_annotations_create),
            web.patch("/api/notes/annotations/{ann_id}", api_annotations_update),
            web.delete("/api/notes/annotations/{ann_id}", api_annotations_delete),
            web.get("/board", page_board),
            web.get("/api/board", api_board_list),
            web.get("/api/board/mentionables", api_board_mentionables),
            web.post("/api/board", api_board_post),
            web.post("/api/board/images", api_board_image_upload),
            web.get("/board/images/{image_id}", board_image),
            web.patch("/api/board/{post_id}", api_board_update),
            web.delete("/api/board/{post_id}", api_board_delete),
            web.get("/approvals", page_approvals),
            web.get("/api/approvals", api_approvals_list),
            web.post("/api/approvals/{approval_id}", api_approvals_decide),
            web.delete("/api/approvals/rules", api_approvals_rule_delete),
            web.patch("/api/approvals/rules", api_approvals_rule_edit),
            web.delete("/api/approvals/blocks/{approval_id}", api_approvals_block_lift),
            web.get("/api/proposals", api_proposals_list),
            web.post("/api/proposals/switch", api_proposals_switch),
            web.post("/api/proposals/{proposal_id}", api_proposals_decide),
            web.static("/static", STATIC_DIR),
        ]
    )
    # App tools (e.g. ml_practice) register /t/<id>/... here, before the catch-all
    # GET /t/{tool_id}/{rest:.*} so their more specific routes win.
    mount_app_tools(app)
    app.add_routes(
        [
            web.get("/t/{tool_id}", tool_page),
            web.get("/t/{tool_id}/", tool_page),
            web.get("/t/{tool_id}/{rest:.*}", tool_page),
        ]
    )

    async def on_cleanup(app: web.Application) -> None:
        await close_chat(app)
        app[NOTES].close()
        app[DB].close()

    app.on_cleanup.append(on_cleanup)
    return app


def main(argv: list[str] | None = None) -> None:
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="study-hub")
    parser.add_argument("--host", default=None, help="override bind host")
    parser.add_argument("--port", type=int, default=None, help="override bind port")
    args = parser.parse_args(argv)
    cfg = Config.from_env()
    host = args.host or cfg.bind_host
    port = args.port or cfg.bind_port
    # Rebuild so bind_* match what we actually listen on (for logs / cookie docs).
    from dataclasses import replace

    cfg = replace(cfg, bind_host=host, bind_port=port)
    app = make_app(cfg)
    # STUDY_HUB_EXTRA_PORTS: comma-separated ports also served on the same host,
    # e.g. keep 8080 alive while moving the main port to 80.
    extra = [int(p) for p in os.environ.get("STUDY_HUB_EXTRA_PORTS", "").split(",") if p.strip()]
    ports = [port, *(p for p in extra if p != port)]
    urls = [f"http://{host}:{p}/" for p in ports]
    ssl_ctx = None
    if cfg.tls_enabled:
        ssl_ctx = make_ssl_context(cfg.tls_cert, cfg.tls_key)
        tls_host = tls_listen_host(cfg, host)
        urls.append(f"https://{tls_host}:{cfg.tls_port}/")
    mcp_app = None
    if cfg.mcp_enabled:
        from study_hub.mcp_server import make_mcp_app

        mcp_app = make_mcp_app(cfg, app[DB], app[NOTES], app[BOARD])
        urls.append(f"http://{cfg.mcp_bind}:{cfg.mcp_port}/mcp (MCP, public as {cfg.mcp_public_url}/mcp)")
        if cfg.mcp_socket is not None:
            urls.append(f"unix:{cfg.mcp_socket} (MCP socket door)")
    elif cfg.mcp_public_url:
        log.warning("STUDY_HUB_MCP_PUBLIC_URL is set without STUDY_HUB_MCP_OWNER_LOGIN; MCP stays off")
    log.info("study-hub listening on %s (data=%s)", ", ".join(urls), cfg.data_dir)
    if ssl_ctx is None and len(ports) == 1 and mcp_app is None:
        web.run_app(app, host=host, port=port, print=None, access_log_class=PathOnlyAccessLogger)
        return

    async def serve() -> None:
        runner = web.AppRunner(app, access_log_class=PathOnlyAccessLogger)
        await runner.setup()
        for p in ports:
            await web.TCPSite(runner, host, p).start()
        if ssl_ctx is not None:
            if cfg.tls_proxy_protocol:
                await ProxyProtocolTLSSite(runner, tls_host, cfg.tls_port, ssl_ctx).start()
            else:
                await web.TCPSite(runner, tls_host, cfg.tls_port, ssl_context=ssl_ctx).start()
            loop = asyncio.get_running_loop()

            def _reload_cert() -> None:
                try:
                    ssl_ctx.load_cert_chain(certfile=str(cfg.tls_cert), keyfile=str(cfg.tls_key))
                    log.info("reloaded TLS certificate from %s", cfg.tls_cert)
                except Exception:
                    log.exception("failed to reload TLS certificate")

            try:
                loop.add_signal_handler(signal.SIGHUP, _reload_cert)
            except (NotImplementedError, RuntimeError):
                log.warning("SIGHUP cert reload is not available on this platform")
        mcp_runner = None
        if mcp_app is not None:
            mcp_runner = web.AppRunner(mcp_app, access_log_class=PathOnlyAccessLogger)
            await mcp_runner.setup()
            await web.TCPSite(mcp_runner, cfg.mcp_bind, cfg.mcp_port).start()
            if cfg.mcp_socket is not None:
                await web.UnixSite(mcp_runner, str(cfg.mcp_socket)).start()
                # Group members (agents) may connect; the hub learns who each caller is from the kernel.
                os.chmod(cfg.mcp_socket, 0o660)
        try:
            await asyncio.Event().wait()
        finally:
            if mcp_runner is not None:
                await mcp_runner.cleanup()
            await runner.cleanup()

    asyncio.run(serve())


if __name__ == "__main__":
    main()
