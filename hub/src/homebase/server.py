"""homebase HTTP server: auth, home page, static tools, and chat."""

from __future__ import annotations

import json
import asyncio
import hashlib
import logging
import os
import re
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, urlparse

from aiohttp import web

from homebase.annotations import AnnotationError, AnnotationStore
from homebase import board_images, plugins
from homebase.auth import AREAS, Auth, AuthError, User
from homebase import board as board_mod
from homebase.board import MAX_BODY_BYTES, BoardError, BoardStore
from homebase.mentions import mentionables
from homebase import chatbot_setup
from homebase.chat import (
    close_chat,
    delete_history,
    fetch_api_models,
    forget_api_settings,
    get_history,
    is_ask_configured,
    load_api_settings,
    post_chat,
    public_api_settings,
    save_api_settings_request,
    setup_chat,
)
from homebase.config import COOKIE_NAME, Config
from homebase.ratelimit import PathOnlyAccessLogger, client_ip, configure as configure_proxies, is_https
from homebase.db import Database
from homebase.notes import (
    NoteError,
    NotesStore,
    content_disposition,
    content_type,
    kind_of,
)
from homebase.static_tool import get_store, put_store, send_static_file
from homebase.tools import ChatConfig, Tool, ToolContext, ToolError, get_tool, load_tool, load_tools, resolve_callable

log = logging.getLogger("homebase")

CFG = web.AppKey("cfg", Config)
DB = web.AppKey("db", Database)
AUTH = web.AppKey("auth", Auth)
TOOLS = web.AppKey("tools", list)
NOTES = web.AppKey("notes", NotesStore)
BOARD = web.AppKey("board", BoardStore)
ANNOTATIONS = web.AppKey("annotations", AnnotationStore)
REQ_USER = web.RequestKey("user", User | None)
STATIC_DIR = Path(__file__).resolve().parents[2] / "static"
HELP_LINK = "<a href='/help'>Help / Tutorials</a>"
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


def require_setup_owner(request: web.Request) -> User:
    """The admin who set up this hub (homebase create-owner): the only one who may change the machine
    it runs on (background service, installing Ollama)."""
    user = require_admin(request)
    with request.app[DB].connect() as conn:
        row = conn.execute("SELECT user_id FROM setup_owner").fetchone()
    if not row or row[0] != user.id:
        raise web.HTTPForbidden(text=json.dumps({"error": "Only the hub's owner can change this machine."}),
                                content_type="application/json")
    return user


def require_area(request: web.Request, area: str) -> User:
    """The signed-in user, if the admin has given them this area (Access page); 403 otherwise."""
    user = require_user(request)
    if not user.can(area):
        raise web.HTTPForbidden(text=json.dumps({"error": f"no access to {area}; ask the owner of this hub"}),
                                content_type="application/json")
    return user


def require_materials(request: web.Request) -> User:
    """Reading the Materials page: the admin, or a user granted it (homebase-admin materials)."""
    user = require_user(request)
    if not user.can_read_materials:
        raise web.HTTPForbidden(text=json.dumps({"error": "no access to Materials"}), content_type="application/json")
    return user


def materials_nav(user: User | None) -> str:
    """Header links: each area the user may open, then the admin's pages and plugin pages."""
    if user is None:
        return ""
    links = []
    if user.can("materials"):
        links.append(("Materials", "/notes"))
    if user.can("board"):
        links.append(("Board", "/board"))
    if user.is_admin:
        links += [("Approvals", "/approvals"), ("Access", "/access"), ("Bots", "/bots"), ("Handoffs", "/handoffs")]
    links += [(n.label, n.href) for n in plugins.active().nav if user.is_admin or not n.admin_only]
    return " ".join(f"<a class='materials' href='{_esc(href)}'>{_esc(label)}</a>" for label, href in links)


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
        secure=is_https(request),
    )


def clear_session_cookie(response: web.StreamResponse, request: web.Request) -> None:
    response.del_cookie(COOKIE_NAME, path="/", secure=is_https(request))


_STATIC_REF = re.compile(r"""((?:src|href)=["'])(/static/[A-Za-z0-9_./-]+)(["'])""")
_static_versions: dict[Path, tuple[tuple[int, int], str]] = {}


def static_version(rel: str) -> str | None:
    """A short hash of one static file's bytes (cached until the file changes), or None if it is missing."""
    path = (STATIC_DIR / rel.removeprefix("/static/")).resolve()
    try:
        path.relative_to(STATIC_DIR.resolve())
        st = path.stat()
    except (ValueError, OSError):
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    cached = _static_versions.get(path)
    if cached is None or cached[0] != stamp:
        cached = (stamp, hashlib.sha256(path.read_bytes()).hexdigest()[:12])
        _static_versions[path] = cached
    return cached[1]


def version_static(html: str) -> str:
    """Add ?v=<hash> to every /static/ src and href. A new release, or a different app on the same
    origin (Study Hub before cutover), then never gets a stale or foreign app.js or app.css out of
    the browser cache. The hash is of the bytes, so the URL changes exactly when the file does."""

    def one(m: re.Match[str]) -> str:
        version = static_version(m.group(2))
        return m.group(0) if version is None else f"{m.group(1)}{m.group(2)}?v={version}{m.group(3)}"

    return _STATIC_REF.sub(one, html)


def html_page(template: str) -> str:
    return version_static((STATIC_DIR / template).read_text(encoding="utf-8"))


SERVICE_SWITCH = (
    "<fieldset id='servicePick' hidden><legend>Background</legend>"
    "<label><input type='checkbox' role='switch' id='serviceToggle'> Keep running in the background</label>"
    "<p class='service-note' id='serviceNote' role='status'></p>"
    "<button type='button' class='text' id='serviceLinger' hidden>Keep running when I'm logged out</button>"
    "</fieldset><script defer src='/static/service.js'></script>"
)


def settings_menu(user: User) -> str:
    return render("settings.html", help_link=HELP_LINK if user.is_admin else "",
                  service=version_static(SERVICE_SWITCH) if user.is_admin else "")


def render(template: str, *, user: User | None = None, **ctx: str) -> str:
    text = html_page(template)
    if user is not None and "{{settings}}" in text:
        text = text.replace("{{settings}}", settings_menu(user))
    for key, value in ctx.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def add_tool_settings(request: web.Request, response: web.StreamResponse) -> None:
    """Give hosted tool pages access to Help without loading the hub's global stylesheet."""
    user = current_user(request)
    if (user is None or not user.is_admin or not request.path.startswith("/t/")
            or request.method not in ("GET", "HEAD") or not isinstance(response, web.Response)
            or response.status != 200 or response.content_type != "text/html"
            or not isinstance(response.body, bytes) or "Content-Encoding" in response.headers):
        return
    try:
        html = response.text
    except (UnicodeError, LookupError):
        return
    if not html or HELP_LINK in html:
        return
    lower = html.lower()
    if "<body" not in lower and "<!doctype html" not in lower and request.path.rstrip("/").count("/") != 2:
        return  # an HTML fragment returned by an adapter, rather than a tool page
    menu = version_static(
        '<link rel="stylesheet" href="/static/tool_settings.css">'
        '<details class="homebase-tool-settings"><summary>Settings</summary>' + HELP_LINK + "</details>"
    )
    closing = lower.rfind("</body>")
    at = closing if closing >= 0 else len(html)
    response.text = html[:at] + menu + html[at:]
    for header in ("Content-Length", "ETag", "Last-Modified"):
        response.headers.pop(header, None)
    response.headers["Cache-Control"] = "no-store"


# --------------------------------------------------------------------------- pages


SAMPLES_SUBJECT = "Sample"
EXAMPLE_QUIZ_ID = "gettysburg-quiz"
EXAMPLE_QUIZ_BUTTON = "<button type='button' class='secondary' id='addExampleQuiz'>Try the example quiz</button>"
EXAMPLE_QUIZ_STATUS = "<p id='exampleQuizStatus' class='status' role='status'></p>"


def samples_dir(cfg: Config) -> Path:
    return cfg.repo_root.parent / "examples" / "materials"


def example_quiz_dir(cfg: Config) -> Path:
    return cfg.repo_root.parent / "examples" / "tools" / EXAMPLE_QUIZ_ID


def example_quiz_available(cfg: Config) -> bool:
    return bool(cfg.tools_extra_dirs) and (example_quiz_dir(cfg) / "tool.toml").is_file()


def example_quiz_prompt_marker(cfg: Config) -> Path:
    return cfg.data_dir / ".example-quiz-prompt-done"


def first_run_card(request: web.Request, user: User) -> str:
    """Offer the bundled quiz only on an empty hub until the owner acts."""
    cfg = request.app[CFG]
    if (not user.is_admin or request.app[TOOLS] or not example_quiz_available(cfg)
            or example_quiz_prompt_marker(cfg).exists()):
        return ""
    # A disabled tool or one added since startup also means this hub has tools.
    if any(manifest.is_file()
           for directory in (cfg.tools_dir, *cfg.tools_extra_dirs)
           for manifest in directory.glob("*/tool.toml")) or request.app[NOTES].notes():
        return ""
    return (
        "<section class='box' id='firstRun' aria-label='Example quiz'><div class='row'>"
        + EXAMPLE_QUIZ_BUTTON
        + "<button type='button' class='text' id='dismissFirstRun'>Hide this</button></div>"
        + EXAMPLE_QUIZ_STATUS + "</section>"
        + version_static("<script src='/static/firstrun.js'></script>")
    )


def update_notice(request: web.Request, user: User) -> str:
    """'New version available' (or a failed automatic update) for the admin, from the last update check."""
    if not user.is_admin:
        return ""
    from homebase import updater

    text = updater.notice(request.app[CFG].data_dir)
    return f"<p class='box update-notice' role='status'>{_esc(text)}</p>" if text else ""


async def page_help(request: web.Request) -> web.Response:
    user = require_admin(request)
    cfg = request.app[CFG]
    if get_tool(request.app[TOOLS], EXAMPLE_QUIZ_ID):
        quiz = f"<a href='/t/{EXAMPLE_QUIZ_ID}/'>Open the example quiz</a>"
    elif example_quiz_available(cfg):
        quiz = EXAMPLE_QUIZ_BUTTON + EXAMPLE_QUIZ_STATUS
    else:
        quiz = "The bundled quiz is unavailable on this hub."
    samples = ""
    if samples_dir(cfg).is_dir() and not request.app[NOTES].notes():
        samples = ("<button type='button' class='secondary' id='addSamples'>Add sample materials</button>"
                   "<p id='sampleMaterialsStatus' class='status' role='status'></p>")
    return web.Response(text=render("help.html", user=user, quiz=quiz, samples=samples), content_type="text/html")


async def download_agent_instructions(request: web.Request) -> web.Response:
    require_admin(request)
    from homebase.board_instructions import example_markdown
    return web.Response(
        text=example_markdown(), content_type="text/markdown", charset="utf-8",
        headers={"Content-Disposition": 'attachment; filename="agent-instructions.example.md"'},
    )


async def api_cloud_agent_prompt(request: web.Request) -> web.Response:
    """Admin-only setup prompt for cloud agents. Never includes a token."""
    require_admin(request)
    from homebase.board_instructions import safe_handle, setup_prompt
    handle = safe_handle(request.query.get("handle", ""))
    cfg = request.app[CFG]
    board_url = str(request.url.origin()).rstrip("/") + "/board"
    prompt = setup_prompt(handle=handle, owner=cfg.owner_handle, board_url=board_url)
    return web.json_response({
        "prompt": prompt,
        "handle": handle,
        "owner": cfg.owner_handle,
        "board_url": board_url,
    })


async def api_notes_samples(request: web.Request) -> web.Response:
    """Copy the sample materials into the library (admin; files that exist are left alone)."""
    require_admin(request)
    src = samples_dir(request.app[CFG])
    store = request.app[NOTES]
    added = []
    for f in sorted(src.glob("*.md")) if src.is_dir() else []:
        if f.name.lower() == "readme.md":
            continue
        rel = f"{SAMPLES_SUBJECT}/{f.name}"
        if not (store.root / rel).exists():
            await asyncio.to_thread(store.save_text, rel, f.read_text(encoding="utf-8"))
            added.append(rel)
    return web.json_response({"ok": True, "added": added})


async def api_tools_example_quiz(request: web.Request) -> web.Response:
    require_admin(request)
    cfg = request.app[CFG]
    tools = request.app[TOOLS]
    if get_tool(tools, EXAMPLE_QUIZ_ID):
        return web.json_response({"ok": True, "added": False})
    if not example_quiz_available(cfg):
        return web.json_response({"error": "The example quiz is unavailable on this hub."}, status=404)
    source = example_quiz_dir(cfg)
    destination = cfg.tools_extra_dirs[0] / EXAMPLE_QUIZ_ID
    try:
        configured = load_tools(cfg.tools_dir, cfg.tools_extra_dirs, include_disabled=True)
        if destination.exists() or destination.is_symlink() or get_tool(configured, EXAMPLE_QUIZ_ID):
            return web.json_response(
                {"error": "An example quiz folder or tool with that ID already exists."}, status=409
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Prepare the tiny bundled tree before making it visible to tool discovery.
        with TemporaryDirectory(prefix=".example-quiz-", dir=destination.parent) as staging:
            staged = Path(staging) / EXAMPLE_QUIZ_ID
            shutil.copytree(source, staged)
            tool = load_tool(staged)
            if tool.id != EXAMPLE_QUIZ_ID or not tool.enabled or tool.root is None or tool.kind != "static":
                raise ToolError("Invalid bundled quiz manifest")
            installed = replace(tool, directory=destination, root=destination / tool.root.relative_to(staged.resolve()))
            staged.rename(destination)
    except (OSError, ValueError, ToolError):
        log.exception("Could not install the example quiz")
        return web.json_response({"error": "Could not install the example quiz."}, status=500)
    # Static tools already use a catch-all route. App adapters keep their startup routes.
    tools.append(installed)
    tools.sort(key=lambda tool: (tool.sort, tool.id))
    try:
        example_quiz_prompt_marker(cfg).touch()
    except OSError:
        log.exception("Could not save the quiz onboarding state")
    return web.json_response({"ok": True, "added": True})


async def api_dismiss_example_quiz(request: web.Request) -> web.Response:
    require_admin(request)
    example_quiz_prompt_marker(request.app[CFG]).touch()
    return web.json_response({"ok": True})


async def page_home(request: web.Request) -> web.StreamResponse:
    user = current_user(request)
    if user is None:
        raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
    cards: list[str] = []
    for tool in request.app[TOOLS] if user.can("tools") else []:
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
        empty = "No tools registered yet." if user.can("tools") else "Nothing is shared with you yet. Ask the owner of this hub."
        cards.append(f"<p class='empty'>{empty}</p>")
    body = render(
        "home.html",
        user=user,
        username=_esc(user.username),
        admin=" <span class='pill'>admin</span>" if user.is_admin else "",
        materials=materials_nav(user),
        cards="\n".join(cards),
        firstrun=update_notice(request, user) + first_run_card(request, user),
    )
    return web.Response(text=body, content_type="text/html")


def _auth_page(request: web.Request, signup: bool, error: str = "", status: int = 200) -> web.Response:
    auth = request.app[AUTH]
    if signup:
        texts = dict(title="create account", action="/signup", mode="signup", autocomplete="new-password",
                     button="Create account", lede="Choose a username and a password (at least 10 characters).",
                     fine="This invite link works once.")
    else:
        texts = dict(title="sign in", action="/login", mode="login", autocomplete="current-password",
                     button="Sign in", lede="Sign in with your username and password.",
                     fine="New here? Ask the owner of this hub for an invite link.")
    if not error and not auth.has_owner():
        error = "This hub has no owner yet. On the server run: homebase create-owner YOUR-NAME"
    hidden = "" if error else "hidden"
    body = render(
        "login.html",
        next=_esc(safe_next(request.query.get("next"))),
        invite=_esc(request.query.get("invite", "")),
        error=_esc(error),
        error_hidden=hidden,
        **texts,
    )
    return web.Response(text=body, content_type="text/html", status=status)


async def page_login(request: web.Request) -> web.Response:
    if current_user(request) is not None:
        raise web.HTTPFound(safe_next(request.query.get("next")))
    return _auth_page(request, signup=False)


async def page_signup(request: web.Request) -> web.Response:
    return _auth_page(request, signup=True)


# --------------------------------------------------------------------------- API


async def _read_form(request: web.Request) -> dict:
    if request.content_type == "application/json":
        body = await request.json()
        return body if isinstance(body, dict) else {}
    return dict(await request.post())


async def _read_creds(request: web.Request) -> tuple[str, str]:
    form = await _read_form(request)
    # "pin" is the old field name; old login pages keep working.
    return str(form.get("username") or ""), str(form.get("password") or form.get("pin") or "")


def _wants_html(request: web.Request) -> bool:
    return request.content_type != "application/json"


async def api_signup(request: web.Request) -> web.StreamResponse:
    """Accounts are made only from an invite link (the owner is made with homebase create-owner)."""
    form = await _read_form(request)
    username = str(form.get("username") or "")
    password = str(form.get("password") or "")
    invite = str(form.get("invite") or request.query.get("invite") or "")
    try:
        user = await _to_thread(request.app[AUTH].signup_with_invite, invite, username, password)
        token = request.app[AUTH].create_session(user.id)
    except AuthError as exc:
        return _auth_error(request, exc)
    return _auth_ok(request, user, token, created=True)


async def api_login(request: web.Request) -> web.StreamResponse:
    username, pin = await _read_creds(request)
    ip = client_ip(request)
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
        return _auth_page(request, signup=request.path == "/signup", error=exc.message, status=exc.status)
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
    user = require_user(request)
    tools = request.app[TOOLS] if user.can("tools") else []
    return web.json_response({"tools": [t.public() for t in tools]})


async def api_tool_store_get(request: web.Request) -> web.Response:
    user = require_area(request, "tools")
    tool = _require_tool(request)
    keys = get_store(request.app[DB], user.id, tool.id)
    return web.json_response({"keys": keys})


async def api_tool_store_put(request: web.Request) -> web.Response:
    user = require_area(request, "tools")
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
    "You are the study assistant on the Materials page, where the notes library lives. Help "
    "them understand, review, and connect what is in the notes, and quiz them when they ask."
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
    if not (user.can("tools") and user.can("ask")):
        raise web.HTTPForbidden(text=json.dumps({"error": "no access to Ask; ask the owner of this hub"}),
                                content_type="application/json")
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
    models = await fetch_api_models(
        request.app, cfg, saved["provider"], saved.get("api_key", ""), base_url=saved.get("base_url")
    )
    return web.json_response({"models": models})


async def api_chat_setup_status(request: web.Request) -> web.Response:
    require_admin(request)
    return await chatbot_setup.handle_setup_status(request, request.app[CFG])


async def api_chat_setup_cloud_test(request: web.Request) -> web.Response:
    require_admin(request)
    return await chatbot_setup.handle_setup_cloud_test(request, request.app[CFG])


async def api_chat_setup_cloud_save(request: web.Request) -> web.Response:
    require_admin(request)
    return await chatbot_setup.handle_setup_cloud_save(request, request.app[CFG])


async def api_chat_setup_ollama_select(request: web.Request) -> web.Response:
    require_admin(request)
    return await chatbot_setup.handle_setup_ollama_select(request, request.app[CFG])


async def api_chat_setup_ollama_pull(request: web.Request) -> web.StreamResponse:
    require_admin(request)
    return await chatbot_setup.handle_setup_ollama_pull(request, request.app[CFG])


async def api_chat_setup_clear(request: web.Request) -> web.Response:
    require_admin(request)
    return await chatbot_setup.handle_setup_clear(request, request.app[CFG])


async def api_health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "service": "homebase"})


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
            user=user,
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
    # Uploaded markup (SVG, HTML, XML) is never shown inline on this origin, only downloaded.
    markup = path.suffix.lower() in {".svg", ".svgz", ".html", ".htm", ".xhtml", ".xml"}
    inline = (not download) and not markup and kind in {"pdf", "image", "md", "txt", "code", "json", "csv"}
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
    if not user.can("board"):
        raise web.HTTPForbidden(text="The agent board is open to the admin and to accounts given Board access.")
    return web.Response(
        text=render("board.html", user=user, username=_esc(user.username), materials=materials_nav(user),
                    can_edit="true" if user.is_admin else "false"),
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
    require_area(request, "board")  # reading; posting, status changes and deletes stay admin-only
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
    entries = mentionables(request.app[BOARD].mentions)
    known = {entry["handle"] for entry in entries}
    with request.app[DB].connect() as conn:
        for row in conn.execute("SELECT handle FROM bot_profiles ORDER BY handle"):
            if row[0] not in known:
                entries.append({"handle": row[0], "label": row[0], "kind": "poll"})
    return web.json_response(entries)


async def api_board_post(request: web.Request) -> web.Response:
    require_admin(request)
    body = await _board_json(request)
    if "author" in body:  # posts from this page are always the owner's; nobody picks their author
        return _board_error(BoardError("author is set by the server and cannot be supplied."))
    try:
        post = await asyncio.to_thread(
            lambda: request.app[BOARD].post(
                board_mod.OWNER, body.get("channel"), body.get("title"), body.get("body"), body.get("tags"), body.get("reply_to"),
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
        if "title" in body or "body" in body:
            if set(body) - {"title", "body"}:
                raise BoardError("Edit title or body in a separate request.")
            post = await asyncio.to_thread(request.app[BOARD].edit, _post_id(request), by=board_mod.OWNER,
                                           title=body.get("title"), body=body.get("body"))
        else:
            post = await asyncio.to_thread(request.app[BOARD].update, _post_id(request),
                                           status=body.get("status"), pinned=pinned, by=board_mod.OWNER)
    except BoardError as exc:
        return _board_error(exc)
    return web.json_response({"ok": True, "post": post.public()})


async def api_board_delete(request: web.Request) -> web.Response:
    require_admin(request)
    if not await asyncio.to_thread(lambda: request.app[BOARD].delete(_post_id(request), by=board_mod.OWNER)):  # admin = the owner
        return web.json_response({"error": "no such post"}, status=404)
    return web.json_response({"ok": True})


async def api_board_image_upload(request: web.Request) -> web.Response:
    """An image pasted or dropped into a post on /board (raw bytes); the page links it in the markdown."""
    require_admin(request)
    try:
        data = await _read_capped(request, board_images.MAX_UPLOAD_BYTES)
        image_id = await asyncio.to_thread(board_images.add, request.app[DB], data, board_mod.OWNER)
    except web.HTTPRequestEntityTooLarge:
        return web.json_response({"error": f"Images can be up to {board_images.MAX_UPLOAD_BYTES // (1024 * 1024)} MB."}, status=413)
    except board_images.ImageError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "id": image_id, "url": board_images.URL_PREFIX + image_id}, status=201)


async def board_image(request: web.Request) -> web.Response:
    require_area(request, "board")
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


# --------------------------------------------------------------------------- handoffs (admin only, read-only)


async def page_handoffs(request: web.Request) -> web.StreamResponse:
    user = current_user(request)
    if user is None:
        raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
    if not user.is_admin:
        raise web.HTTPForbidden(text="The Handoffs page is open to the admin account only.")
    return web.Response(
        text=render("handoffs.html", user=user, username=_esc(user.username), materials=materials_nav(user)),
        content_type="text/html",
    )


def _handoff_error(exc: Exception) -> web.Response:
    return web.json_response({"error": str(exc)}, status=404 if "no handoff named" in str(exc) else 400)


async def api_handoffs(request: web.Request) -> web.Response:
    from homebase.handoffs import HandoffStore

    require_admin(request)
    found = await asyncio.to_thread(HandoffStore(request.app[DB]).list, "all")
    return web.json_response({"handoffs": [h.as_dict(summary=False) for h in found]})


async def api_handoff(request: web.Request) -> web.Response:
    from homebase.handoffs import HandoffError, HandoffStore

    require_admin(request)
    store = HandoffStore(request.app[DB])
    name = request.match_info["name"]
    try:
        handoff, _ = await asyncio.to_thread(store.get, name)
        backups = await asyncio.to_thread(store.backups, name)
    except HandoffError as exc:
        return _handoff_error(exc)
    return web.json_response({"handoff": handoff.as_dict(), "backups": backups})


async def api_handoff_archive(request: web.Request) -> web.Response:
    from homebase.handoffs import HandoffError, HandoffStore

    require_admin(request)
    try:
        from_seq = int(request.query.get("from_seq", "1"))
        entries, next_seq = await asyncio.to_thread(HandoffStore(request.app[DB]).archive, request.match_info["name"],
                                                    from_seq, 100, 512 * 1024)
    except ValueError as exc:  # HandoffError is a ValueError, and so is a bad from_seq
        return _handoff_error(exc)
    return web.json_response({"entries": [e.as_dict() for e in entries], "next_seq": next_seq})


# --------------------------------------------------------------------------- access (admin only)


async def page_access(request: web.Request) -> web.StreamResponse:
    user = current_user(request)
    if user is None:
        raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
    if not user.is_admin:
        raise web.HTTPForbidden(text="The Access page is open to the admin account only.")
    return web.Response(
        text=render("access.html", user=user, username=_esc(user.username), materials=materials_nav(user)),
        content_type="text/html",
    )


async def api_access(request: web.Request) -> web.Response:
    require_admin(request)
    auth = request.app[AUTH]
    users, invites = await asyncio.to_thread(lambda: (auth.list_users(), auth.list_invites()))
    return web.json_response({
        "areas": [{"id": k, "label": v} for k, v in AREAS.items()],
        "users": [{"username": u.username, "is_admin": u.is_admin, "access": sorted(u.access),
                   "created_at": u.created_at} for u in users],
        "invites": invites,
    })


async def api_access_update(request: web.Request) -> web.Response:
    require_admin(request)
    body = await _board_json(request)
    area, allowed = str(body.get("area") or ""), body.get("allowed") is True
    try:
        user = await asyncio.to_thread(request.app[AUTH].set_access, request.match_info["username"], area, allowed)
    except AuthError as exc:
        return web.json_response({"error": exc.message}, status=exc.status)
    if user.is_admin:
        return web.json_response({"error": "The admin has every area."}, status=400)
    return web.json_response({"ok": True, "access": sorted(user.access)})


async def api_invite_create(request: web.Request) -> web.Response:
    require_admin(request)
    body = await _board_json(request)
    access = body.get("access") or []
    if not isinstance(access, list):
        return web.json_response({"error": "access must be a list"}, status=400)
    try:
        token = await asyncio.to_thread(request.app[AUTH].create_invite, [str(a) for a in access])
    except AuthError as exc:
        return web.json_response({"error": exc.message}, status=exc.status)
    url = f"{request.scheme}://{request.host}/signup?invite={token}"
    return web.json_response({"ok": True, "url": url}, status=201)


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
    if not user.can("tools"):
        raise web.HTTPForbidden(text="Study tools aren't shared with your account yet. Ask the owner of this hub.")
    if tool.kind == "static":
        if tool.root is None or not tool.root.is_dir():
            raise web.HTTPNotFound(text="This tool's files are not available on this machine.")
        return await send_static_file(request, tool.root, rest, tool.id, user, request.app[DB], tool)
    # app tools without a mounted adapter fall through to a placeholder.
    return web.Response(
        text=render(
            "placeholder.html",
            user=user,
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
        if not user.can("tools"):
            raise web.HTTPForbidden(text="Study tools aren't shared with your account yet.")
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
        # Not "no-referrer": that makes Chrome send "Origin: null" on a plain form POST, which origin_ok
        # (rightly) refuses, so the sign-in form broke whenever app.js did not load. same-origin sends the
        # real Origin to ourselves and nothing to other sites.
        "Referrer-Policy": "same-origin",
        "X-Frame-Options": "DENY",
    }


def make_app(config: Config | None = None) -> web.Application:
    cfg = config or Config.from_env()
    board_mod.set_owner(cfg.owner_handle)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.data_dir.chmod(0o700)
    cfg.log_dir.mkdir(parents=True, exist_ok=True)

    configure_proxies(cfg.trusted_proxies)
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
        for guard_check in plugins.active().web_guards:
            guard_check(request, cfg)
        method = request.method.upper()
        upgrade = request.headers.get("Upgrade", "").lower() == "websocket"
        if method not in ("GET", "HEAD", "OPTIONS") or upgrade:
            if not origin_ok(request):
                raise web.HTTPForbidden(text="cross-origin request refused")
        request[REQ_USER] = auth.resolve_session(request.cookies.get(COOKIE_NAME))
        response = await handler(request)
        if not (upgrade or response.prepared):
            add_tool_settings(request, response)
            # Static files may be cached but are revalidated (ETag/Last-Modified -> 304), so the
            # 1.7 MB pdf.js bundle isn't downloaded again on every Materials visit.
            if request.path.startswith("/static/"):
                # ?v=<hash of the bytes> URLs never change content; plain ones are revalidated (ETag).
                versioned = "v" in request.query and request.method in ("GET", "HEAD") and response.status == 200
                response.headers.setdefault(
                    "Cache-Control", "public, max-age=31536000, immutable" if versioned else "no-cache"
                )
            else:
                response.headers.setdefault("Cache-Control", "no-store")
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
    setup_chat(app, cfg, notes)
    from homebase import bots_web
    bots_web.routes(app)
    from homebase import service_web
    service_web.routes(app)
    from homebase import ollama_web
    ollama_web.routes(app)
    from homebase import health
    health.routes(app)

    app.add_routes(
        [
            web.get("/", page_home),
            web.get("/help", page_help),
            web.get("/help/agent-instructions", download_agent_instructions),
            web.get("/api/help/cloud-agent-prompt", api_cloud_agent_prompt),
            web.get("/login", page_login),
            web.get("/health", api_health),
            web.post("/api/signup", api_signup),
            web.get("/signup", page_signup),
            web.post("/signup", api_signup),
            web.post("/api/login", api_login),
            web.post("/login", api_login),
            web.post("/api/logout", api_logout),
            web.post("/logout", api_logout),
            web.get("/api/me", api_me),
            web.get("/api/tools", api_tools),
            web.post("/api/tools/example-quiz", api_tools_example_quiz),
            web.post("/api/tools/example-quiz/dismiss", api_dismiss_example_quiz),
            web.get("/api/tools/{tool_id}/store", api_tool_store_get),
            web.put("/api/tools/{tool_id}/store", api_tool_store_put),
            web.get("/api/chat/api-settings", api_chat_api_settings),
            web.put("/api/chat/api-settings", api_chat_api_settings_save),
            web.delete("/api/chat/api-settings", api_chat_api_settings_forget),
            web.get("/api/chat/api-settings/models", api_chat_api_models),
            web.get("/api/chat/setup/status", api_chat_setup_status),
            web.post("/api/chat/setup/cloud/test", api_chat_setup_cloud_test),
            web.post("/api/chat/setup/cloud", api_chat_setup_cloud_save),
            web.post("/api/chat/setup/ollama/select", api_chat_setup_ollama_select),
            web.post("/api/chat/setup/ollama/pull", api_chat_setup_ollama_pull),
            web.delete("/api/chat/setup", api_chat_setup_clear),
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
            web.post("/api/notes/samples", api_notes_samples),
            web.get("/handoffs", page_handoffs),
            web.get("/api/handoffs", api_handoffs),
            web.get("/api/handoffs/{name}", api_handoff),
            web.get("/api/handoffs/{name}/archive", api_handoff_archive),
            web.get("/access", page_access),
            web.get("/api/access", api_access),
            web.patch("/api/access/{username}", api_access_update),
            web.post("/api/invites", api_invite_create),
            web.get("/board", page_board),
            web.get("/api/board", api_board_list),
            web.get("/api/board/mentionables", api_board_mentionables),
            web.post("/api/board", api_board_post),
            web.post("/api/board/images", api_board_image_upload),
            web.get("/board/images/{image_id}", board_image),
            web.patch("/api/board/{post_id}", api_board_update),
            web.delete("/api/board/{post_id}", api_board_delete),
            web.static("/static", STATIC_DIR),
        ]
    )
    from homebase import approvals_web  # imports from this module, so not at the top

    approvals_web.add_routes(app)
    registry = plugins.load(cfg.plugins, activate=True)
    for add in registry.routes:
        add(app)
    for start in registry.startup:
        start(app)
    # App tools register /t/<id>/... here, before the catch-all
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


def _load_env_file() -> None:
    import homebase
    from homebase import envfile

    path = envfile.load()
    homebase._accept_legacy_env()
    if path is not None:
        log.info("settings from %s", path)


def main(argv: list[str] | None = None) -> None:
    import argparse
    import sys

    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["create-owner"]:  # `homebase create-owner NAME`, the same as homebase-admin's
        from homebase import admin_cli

        admin_cli.main(argv)
        return
    if argv[:1] == ["bots"]:
        from homebase import bots

        _load_env_file()
        raise SystemExit(bots.main(argv[1:]))
    if argv[:1] == ["idle-compact"]:
        from homebase import idle_compact

        raise SystemExit(idle_compact.main(argv[1:]))
    if argv[:1] == ["doctor"]:
        from homebase import doctor

        raise SystemExit(doctor.main(argv[1:]))
    if argv[:1] == ["service"]:
        from homebase import service

        raise SystemExit(service.main(argv[1:]))
    if argv[:1] in (["update"], ["autoupdate"]):
        from homebase import updater

        raise SystemExit(updater.main(argv))
    _load_env_file()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="homebase")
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
    # HOMEBASE_EXTRA_PORTS: comma-separated ports also served on the same host,
    # e.g. keep 8080 alive while moving the main port to 80.
    extra = [int(p) for p in os.environ.get("HOMEBASE_EXTRA_PORTS", "").split(",") if p.strip()]
    ports = [port, *(p for p in extra if p != port)]
    urls = [f"http://{host}:{p}/" for p in ports]
    registry = plugins.active()
    mcp_app = None
    if cfg.mcp_enabled:
        from homebase.mcp_server import make_mcp_app

        mcp_app = make_mcp_app(cfg, app[DB], app[NOTES], app[BOARD])
        public = f", public as {cfg.mcp_public_url}/mcp" if cfg.mcp_public_url else ""
        urls.append(f"http://{cfg.mcp_bind}:{cfg.mcp_port}/mcp (MCP{public})")
        if cfg.mcp_socket is not None:
            urls.append(f"unix:{cfg.mcp_socket} (MCP socket door)")
    log.info("homebase listening on %s (data=%s)", ", ".join(urls), cfg.data_dir)
    if not registry.sites and len(ports) == 1 and mcp_app is None:
        web.run_app(app, host=host, port=port, print=None, access_log_class=PathOnlyAccessLogger)
        return

    async def serve() -> None:
        runner = web.AppRunner(app, access_log_class=PathOnlyAccessLogger)
        await runner.setup()
        for p in ports:
            await web.TCPSite(runner, host, p).start()
        for start_sites in registry.sites:
            for url in await start_sites(runner, cfg):
                log.info("homebase also listening on %s", url)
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
