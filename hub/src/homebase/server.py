"""homebase HTTP server: auth, home page, static tools, and chat."""

from __future__ import annotations

import json
import asyncio
import html
import hashlib
import hmac
import logging
import os
import re
import shutil
import signal
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, unquote, urlparse

from aiohttp import web

from homebase.annotations import AnnotationError, AnnotationStore
from homebase import board_images, connections, mcp_access, plugins, tabs
from homebase.spaces import Spaces
from homebase.auth import Auth, AuthError, User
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
from homebase.db import Database, hub_lock
from homebase.materials import NOTES_CHAT_ID, AccessError, Materials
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
MATERIALS = web.AppKey("materials", Materials)
BOARD = web.AppKey("board", BoardStore)
SPACES = web.AppKey("spaces", Spaces)
ANNOTATIONS = web.AppKey("annotations", AnnotationStore)
REQ_USER = web.RequestKey("user", User | None)
STATIC_DIR = Path(__file__).resolve().parents[2] / "static"
HELP_LINK = "<a href='/help'>Help / Tutorials</a>"
TOOL_HOME_LINK = '<a class="homebase-home" href="/">← homebase</a>'
_HOME_SLOT = re.compile(r"<[A-Za-z][^>]*?\sdata-homebase-home\b[^>]*>")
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


def require_home(request: web.Request) -> User:
    """The hub's owner: approvals and the bots on this machine are theirs, whoever else is an admin."""
    user = require_user(request)
    if not user.is_home:
        raise web.HTTPForbidden(text=json.dumps({"error": "Only the hub's owner has this."}),
                                content_type="application/json")
    return user


def own_board(request: web.Request, area: str = "board") -> BoardStore:
    """The signed-in account's own Board, Bot talk and memory (spaces.py), never another's; 403 without AREA."""
    return request.app[SPACES].for_user(require_area(request, area))


def page_csrf(request: web.Request) -> str:
    """What a page's buttons send back in X-Bot-CSRF: tied to this sign-in."""
    token = request.cookies.get(COOKIE_NAME, "")
    return hmac.new(token.encode(), b"homebase/bots/v1", hashlib.sha256).hexdigest() if token else ""


def own_talk(request: web.Request) -> BoardStore:
    """own_board for a click in Bot talk: same site, and from a page this sign-in opened."""
    store, csrf = own_board(request), page_csrf(request)
    if not csrf or not origin_ok(request) or not hmac.compare_digest(csrf, request.headers.get("X-Bot-CSRF", "")):
        raise web.HTTPForbidden(text="Refresh the page and retry.")
    return store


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
    """Every tab the user may open as plain links, for a plugin page with a bar of its own. Hub pages use hub_nav."""
    if user is None:
        return ""
    links = [(a.label, a.href) for a in tabs.menu(user)]
    links += [(n.label, n.href) for n in plugins.active().nav if not n.admin_only]
    return " ".join(f"<a class='materials' href='{_esc(href)}'>{_esc(label)}</a>" for label, href in links)


def hub_nav(user: User) -> str:
    """The side menu: the start page first, then the user's tabs in their groups (tabs.Area.group).
    A group the user has nothing in is left out. Plugin tabs have no group, so they join the top list."""
    link = "<a class='materials' href='{}'>{}</a>".format
    start = "Tools" if user.can("tools") else "Home"
    groups: dict[str, list[str]] = {"": [f"<a class='start' href='/'>{start}</a>"]}
    for area in tabs.menu(user):
        items = groups.setdefault(area.group, [])
        items.append(link(_esc(area.href), _esc(area.label)))
        if area.id == "board":
            items.append(link("/board?tab=bots", "Bot talk"))
    groups[""] += [link(_esc(n.href), _esc(n.label)) for n in plugins.active().nav if not n.admin_only]
    out = []
    for name, items in groups.items():
        label = f"<h2 id='nav-{name.lower()}'>{_esc(name)}</h2>" if name else ""
        named = f" role='group' aria-labelledby='nav-{name.lower()}'" if name else ""
        out.append(f"<div class='nav-group'{named}>{label}{''.join(items)}</div>")
    return "".join(out)


def hub_header(user: User) -> str:
    """The header of every hub page. layout.css shows it as a side menu, or as a top bar when space is short."""
    return (html_page("header.html").replace("{{nav}}", hub_nav(user))
            .replace("{{role}}", " <span class='pill'>admin</span>" if user.is_admin else "")
            .replace("{{settings}}", settings_menu(user)).replace("{{username}}", _esc(user.username)))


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


async def favicon_ico(request: web.Request) -> web.StreamResponse:
    """Browsers ask for /favicon.ico on their own; pages link the SVG and PNG icons under /static/."""
    return web.FileResponse(STATIC_DIR / "favicon-32.png", headers={"Content-Type": "image/png"})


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
    if user is not None and "{{header}}" in text:
        text = text.replace("{{header}}", hub_header(user))
    for key, value in ctx.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def add_tool_home_link(request: web.Request, response: web.StreamResponse) -> None:
    """Tool pages have no hub header. A tool marks where a "← homebase" link goes (e.g. the start of its
    top bar) with an element carrying data-homebase-home; the hub puts the link there, in the bar's own
    font and colour. Done on the response, so every tool that has the spot gets it, including tools
    added later, with no hub edits. Pages without the spot are left as they are."""
    user = current_user(request)
    if (user is None or not request.path.startswith("/t/")
            or request.method not in ("GET", "HEAD") or not isinstance(response, web.Response)
            or response.status != 200 or response.content_type != "text/html"
            or not isinstance(response.body, bytes) or "Content-Encoding" in response.headers):
        return
    try:
        html = response.text
    except (UnicodeError, LookupError):
        return
    if not html or TOOL_HOME_LINK in html:
        return
    slot = _HOME_SLOT.search(html)
    if slot is None:
        return
    style = version_static('<link rel="stylesheet" href="/static/tool_settings.css">')
    html = html[: slot.end()] + TOOL_HOME_LINK + html[slot.end():]
    closing = html.lower().rfind("</body>")
    at = closing if closing >= 0 else len(html)
    response.text = html[:at] + style + html[at:]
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
           for manifest in directory.glob("*/tool.toml")) or request.app[MATERIALS].view(user).notes():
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
    if samples_dir(cfg).is_dir() and not request.app[MATERIALS].view(user).notes():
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
    """Copy the sample materials into the admin's own library (files that exist are left alone)."""
    user = require_admin(request)
    src = samples_dir(request.app[CFG])
    store, materials = request.app[NOTES], request.app[MATERIALS]
    library = materials.library_of(user)
    added = []
    for f in sorted(src.glob("*.md")) if src.is_dir() else []:
        if f.name.lower() == "readme.md":
            continue
        rel = f"{library}/{SAMPLES_SUBJECT}/{f.name}" if library else f"{SAMPLES_SUBJECT}/{f.name}"
        if not (store.root / rel).exists():
            text = f.read_text(encoding="utf-8")
            await asyncio.to_thread(materials.save, user, rel, len(text.encode("utf-8")),
                                    lambda rel=rel, text=text: store.save_text(rel, text))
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
    for tool in [t for t in request.app[TOOLS] if t.visible_to(user)]:
        cards.append(
            "<a class='card' href='/t/{id}/'>"
            "<h2>{name}</h2>"
            "<p>{desc}</p>"
            "</a>".format(
                id=_esc(tool.id),
                name=_esc(tool.name),
                desc=_esc(tool.description or "No description."),
            )
        )
    if not user.can("tools"):  # an account without Tools starts from the tabs it has
        cards += [f"<a class='card' href='{_esc(a.href)}'><h2>{_esc(a.label)}</h2><p>{_esc(a.description)}</p></a>" for a in tabs.menu(user)]
    if not user.is_home and not user.can("ai_apps"):
        def remaining() -> bool:
            left = mcp_access.tokens(request.app[DB], user.id)
            return bool(left["api"] or left["oauth"] or connections.services(request.app[CFG], user))

        if await asyncio.to_thread(remaining):
            cards.append("<a class='card' href='/connect'><h2>Connect AI apps</h2>"
                         "<p>Connect AI apps is off. Here you can sign out your own apps and remove your own logins.</p></a>")
    if not cards:
        empty = "No tools registered yet." if user.can("tools") else "Nothing is shared with you yet. Ask the owner of this hub."
        cards.append(f"<p class='empty'>{empty}</p>")
    body = render(
        "home.html",
        user=user,
        cards="\n".join(cards),
        title="Tools" if user.can("tools") else "Home",
        notice=update_notice(request, user),
        firstrun=first_run_card(request, user),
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
    tools = [t for t in request.app[TOOLS] if t.visible_to(user)]
    return web.json_response({"tools": [t.public() for t in tools]})


async def api_tool_store_get(request: web.Request) -> web.Response:
    user = require_area(request, "tools")
    tool = _require_tool(request, user)
    keys = get_store(request.app[DB], user.id, tool.id)
    return web.json_response({"keys": keys})


async def api_tool_store_put(request: web.Request) -> web.Response:
    user = require_area(request, "tools")
    tool = _require_tool(request, user)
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
    return _require_tool(request, user)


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
    # Everyone with Materials has a library of their own and sees only that one, admins too. An admin
    # can also copy or move its own materials to an account; that part is hidden for the others and
    # refused server-side.
    reader = not user.is_admin
    return web.Response(
        text=render(
            "notes.html",
            user=user,
            body_class="reader" if reader else "",
            add_hidden="",
            lede=READER_LEDE if reader else ADMIN_LEDE,
        ),
        content_type="text/html",
    )


READER_LEDE = (
    "Your own folders and notes, plus anything shared with you. Only you and the people you share with can see your library."
)
ADMIN_LEDE = (
    "Your own folders and notes, kept apart from other accounts. Use the ⋯ menu on any folder or document to share or delete it."
)


def _note_error(exc: NoteError) -> web.Response:
    return web.json_response({"error": str(exc)}, status=400)


def _access_error(exc: AccessError) -> web.Response:
    return web.json_response({"error": str(exc)}, status=403)


async def _read_capped(request: web.Request, limit: int) -> bytes:
    data = bytearray()
    async for chunk in request.content.iter_chunked(64 * 1024):
        data.extend(chunk)
        if len(data) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(data))
    return bytes(data)


def _materials_view(request: web.Request, user: User):
    return request.app[MATERIALS].view(user)


def _note_json(note, user: User, *, access: str = "owner", owner: str | None = None, shared_count: int = 0) -> dict:
    """One material for the page, with ownership and sharing permissions."""
    is_owner = access == "owner"
    return {
        **note.public(),
        "owner": owner or user.username,
        "access": access,
        "shared": not is_owner,
        "can_change": access in ("owner", "edit"),
        "can_delete": is_owner,
        "can_share": is_owner,
        "shared_count": shared_count if is_owner else 0,
    }


async def api_notes_list(request: web.Request) -> web.Response:
    user = require_materials(request)
    materials = request.app[MATERIALS]
    own = materials.own_view(user)
    full = _materials_view(request, user)
    mine = materials.library_of(user)

    def collect():
        counts = materials.share_counts(user)
        groups = {}
        for name in own.subjects():
            folder_path = f"{mine}/{name}" if mine else name
            groups[name.lower()] = {
                "name": name,
                "key": name,
                "path": folder_path,
                "library": mine,
                "mine": True,
                "owner": user.username,
                "access": "owner",
                "can_delete": True,
                "can_share": True,
                "shared_count": counts.get(folder_path, 0),
                "notes": [],
            }
        for note in own.notes():
            groups[own.subject_key(note.path).lower()]["notes"].append(
                _note_json(note, user, access="owner", owner=user.username, shared_count=counts.get(note.path, 0))
            )
        own_list = sorted(groups.values(), key=lambda g: g["name"].lower())

        entries = materials.shared_entries(user)
        shared_folders = [e for e in entries if e["kind"] == "folder"]
        shared_files = [e for e in entries if e["kind"] == "file"]
        folder_prefixes = {e["path"] + "/" for e in shared_folders}
        file_access = {e["path"]: e["access"] for e in shared_files}
        all_visible = full.notes()

        shared_out = []
        for entry in shared_folders:
            prefix = entry["path"] + "/"
            folder_name = entry["path"].split("/")[-1]
            folder_notes = []
            for note in all_visible:
                if note.path.startswith(prefix):
                    eff = "edit" if entry["access"] == "edit" or file_access.get(note.path) == "edit" else "view"
                    folder_notes.append(_note_json(note, user, access=eff, owner=entry["owner"]))
            shared_out.append({
                "kind": "folder",
                "path": entry["path"],
                "name": folder_name,
                "owner": entry["owner"],
                "access": entry["access"],
                "can_change": entry["access"] == "edit",
                "notes": folder_notes,
            })

        by_path = {n.path: n for n in all_visible}
        for entry in shared_files:
            if any(entry["path"].startswith(pref) for pref in folder_prefixes):
                continue
            note = by_path.get(entry["path"])
            if note is None:
                continue
            folder_name = full.subject_key(note.path)
            shared_out.append({
                "kind": "file",
                "path": note.path,
                "name": note.title,
                "folder": folder_name,
                "owner": entry["owner"],
                "access": entry["access"],
                "can_change": entry["access"] == "edit",
                "note": _note_json(note, user, access=entry["access"], owner=entry["owner"]),
            })
        return own_list, shared_out

    groups, shared = await asyncio.to_thread(collect)
    return web.json_response({"library": mine, "admin": user.is_admin, "subjects": groups, "shared": shared})


async def api_notes_search(request: web.Request) -> web.Response:
    user = require_materials(request)
    query = request.query.get("q", "")
    subject = request.query.get("subject") or None
    hits = await asyncio.to_thread(_materials_view(request, user).search, query, subject, 20)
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
    user = require_materials(request)
    store = _materials_view(request, user)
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
    access, owner = await asyncio.to_thread(request.app[MATERIALS].access_for, user, info.path)
    return web.json_response({**_note_json(info, user, access=access or "view", owner=owner), "text": text, "view": view})


async def api_notes_raw(request: web.Request) -> web.StreamResponse:
    user = require_materials(request)
    store = _materials_view(request, user)
    try:
        path = store.resolve(request.query.get("path", ""))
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
            rel = store.rel_of(path)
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
    user = require_materials(request)
    rel = request.query.get("path", "")
    materials = request.app[MATERIALS]
    try:
        await asyncio.to_thread(materials.write_access, user, rel)  # answer before reading the body
    except NoteError as exc:
        return _note_error(exc)
    except AccessError as exc:
        return _access_error(exc)
    try:
        body = json.loads(await _read_capped(request, MAX_NOTE_TEXT_BYTES))
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("text"), str):
        return web.json_response({"error": "JSON body with a text field required"}, status=400)
    text = body["text"]
    try:
        info = await asyncio.to_thread(
            materials.save, user, rel, len(text.encode("utf-8")),
            lambda: request.app[NOTES].save_text(rel, text),
        )
    except NoteError as exc:
        return _note_error(exc)
    except AccessError as exc:
        return _access_error(exc)
    except OSError:
        log.exception("materials: saving %r failed", rel)
        return web.json_response({"error": "Couldn't save it; nothing changed."}, status=500)
    return web.json_response({"ok": True, "note": info.public()})


async def api_notes_create_subject(request: web.Request) -> web.Response:
    user = require_materials(request)
    try:
        body = json.loads(await _read_capped(request, 4096))
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("name"), str):
        return web.json_response({"error": "JSON body with a name field required"}, status=400)
    try:
        name = await asyncio.to_thread(request.app[MATERIALS].create_subject, user, body["name"])
    except NoteError as exc:
        return _note_error(exc)
    return web.json_response({"ok": True, "name": name}, status=201)


MAX_SUBJECT_FIELD_BYTES = 1024


async def api_notes_upload(request: web.Request) -> web.Response:
    user = require_materials(request)
    if not request.content_type.startswith("multipart/"):
        return web.json_response({"error": "multipart form required"}, status=400)
    reader = await request.multipart()
    subject, folder_path, files, total = "", "", [], 0
    while (part := await reader.next()) is not None:
        if part.name in ("subject", "folder_path"):
            raw = bytearray()
            while chunk := await part.read_chunk(256):
                raw.extend(chunk)
                if len(raw) > MAX_SUBJECT_FIELD_BYTES:
                    return web.json_response({"error": "Folder name too long."}, status=400)
            val = raw.decode("utf-8", errors="replace")
            if part.name == "subject":
                subject = val
            else:
                folder_path = val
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
    materials = request.app[MATERIALS]
    try:
        library, target_subject = await asyncio.to_thread(materials.upload_target, user, subject, folder_path or None)
    except AccessError as exc:
        return _access_error(exc)
    except NoteError as exc:
        return _note_error(exc)
    saved, errors = [], []
    for name, data in files:
        try:
            rel = store.upload_path(target_subject, name, library)
            info = await asyncio.to_thread(
                materials.save, user, rel, len(data),
                lambda name=name, data=data: store.save_upload(target_subject, name, data, library),
                True,  # a replaced upload stays in the trash, so charge its full size
            )
            saved.append(info.public())
        except (NoteError, AccessError) as exc:
            errors.append(f"{name}: {exc}")
        except OSError:
            log.exception("materials: saving upload %r failed", name)
            errors.append(f"{name}: Couldn't save it; nothing changed.")
    return web.json_response({"saved": saved, "errors": errors}, status=200 if saved else 400)


async def api_notes_file_delete(request: web.Request) -> web.Response:
    user = require_materials(request)
    try:
        moved = await asyncio.to_thread(request.app[MATERIALS].trash, user, request.query.get("path", ""))
    except NoteError as exc:
        return _note_error(exc)
    except AccessError as exc:
        return _access_error(exc)
    except OSError:
        log.exception("materials: moving %r to the trash failed", request.query.get("path", ""))
        return web.json_response({"error": "Couldn't move that to the trash; nothing changed."}, status=500)
    return web.json_response({"ok": True, "trashed": moved})


async def api_notes_accounts(request: web.Request) -> web.Response:
    user = require_admin(request)
    return web.json_response({"users": await asyncio.to_thread(request.app[MATERIALS].accounts, user)})


async def api_notes_transfer(request: web.Request) -> web.Response:
    """Copy or move the admin's own materials into another account's library. JSON {username, path}
    for one file, or {username, subject} for a whole subject; move: bool; apply: bool (false = only
    list what would happen)."""
    user = require_admin(request)
    try:
        body = json.loads(await _read_capped(request, 4096))
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("username"), str):
        return web.json_response({"error": "JSON body with username required"}, status=400)
    if isinstance(body.get("path"), str):
        source = {"path": body["path"]}  # exactly that file
    elif isinstance(body.get("subject"), str):
        source = {"subject": body["subject"]}
    else:
        return web.json_response({"error": "path or subject required"}, status=400)
    try:
        result = await asyncio.to_thread(
            request.app[MATERIALS].transfer, user, username=body["username"], **source,
            move=body.get("move") is True, apply=body.get("apply") is True)
    except NoteError as exc:
        return _note_error(exc)
    except OSError:
        log.exception("materials: copying to %r failed", body.get("username"))
        return web.json_response({"error": "Couldn't copy that; nothing changed."}, status=500)
    return web.json_response(result)


async def api_notes_delete_subject(request: web.Request) -> web.Response:
    user = require_materials(request)
    name = request.query.get("name", "")
    if not name and request.can_read_body:
        try:
            body = json.loads(await _read_capped(request, 4096))
        except ValueError:
            body = None
        if isinstance(body, dict) and isinstance(body.get("name"), str):
            name = body["name"]
    if not name:
        return web.json_response({"error": "Folder name required."}, status=400)
    try:
        result = await asyncio.to_thread(request.app[MATERIALS].delete_folder, user, name)
    except NoteError as exc:
        return _note_error(exc)
    except AccessError as exc:
        return _access_error(exc)
    except OSError:
        log.exception("materials: deleting folder %r failed", name)
        return web.json_response({"error": "Couldn't delete that folder; nothing changed."}, status=500)
    return web.json_response(result)


async def api_notes_share_targets(request: web.Request) -> web.Response:
    user = require_materials(request)
    return web.json_response({"users": await asyncio.to_thread(request.app[MATERIALS].share_targets, user)})


async def api_notes_shares_list(request: web.Request) -> web.Response:
    user = require_materials(request)
    path = request.query.get("path", "")
    try:
        norm, shares = await asyncio.to_thread(request.app[MATERIALS].list_shares, user, path)
    except AccessError as exc:
        return _access_error(exc)
    except NoteError as exc:
        return _note_error(exc)
    return web.json_response({"path": norm, "shares": shares})


async def api_notes_shares_set(request: web.Request) -> web.Response:
    user = require_materials(request)
    try:
        body = json.loads(await _read_capped(request, 4096))
    except ValueError:
        body = None
    if (
        not isinstance(body, dict)
        or not isinstance(body.get("path"), str)
        or not isinstance(body.get("username"), str)
        or not isinstance(body.get("access"), str)
    ):
        return web.json_response({"error": "JSON body with path, username and access required"}, status=400)
    try:
        share = await asyncio.to_thread(
            request.app[MATERIALS].set_share, user, body["path"], body["username"], body["access"]
        )
    except AccessError as exc:
        return _access_error(exc)
    except NoteError as exc:
        return _note_error(exc)
    return web.json_response({"ok": True, "share": share})


async def api_notes_shares_delete(request: web.Request) -> web.Response:
    user = require_materials(request)
    path = request.query.get("path", "")
    username = request.query.get("username", "")
    if (not path or not username) and request.can_read_body:
        try:
            body = json.loads(await _read_capped(request, 4096))
        except ValueError:
            body = None
        if isinstance(body, dict):
            path = path or str(body.get("path") or "")
            username = username or str(body.get("username") or "")
    if not path or not username:
        return web.json_response({"error": "path and username required"}, status=400)
    try:
        removed = await asyncio.to_thread(request.app[MATERIALS].revoke_share, user, path, username)
    except AccessError as exc:
        return _access_error(exc)
    except NoteError as exc:
        return _note_error(exc)
    return web.json_response({"ok": True, "removed": removed})


async def api_notes_copy(request: web.Request) -> web.Response:
    user = require_materials(request)
    try:
        body = json.loads(await _read_capped(request, 4096))
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("path"), str):
        return web.json_response({"error": "JSON body with path required"}, status=400)
    try:
        result = await asyncio.to_thread(request.app[MATERIALS].copy_shared, user, body["path"])
    except AccessError as exc:
        return _access_error(exc)
    except NoteError as exc:
        return _note_error(exc)
    except OSError:
        log.exception("materials: copying shared %r failed", body.get("path"))
        return web.json_response({"error": "Couldn't make a copy; nothing changed."}, status=500)
    return web.json_response(result)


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
        info = await asyncio.to_thread(_materials_view(request, user).info, request.query.get("path", ""))
    except NoteError as exc:
        return _note_error(exc)
    items = await asyncio.to_thread(lambda: request.app[ANNOTATIONS].list(info.path))
    return web.json_response({"path": info.path, "annotations": [a.public() for a in items]})


async def api_annotations_create(request: web.Request) -> web.Response:
    user = require_materials(request)
    body = await _annotation_json(request)
    try:
        info = await asyncio.to_thread(_materials_view(request, user).info, str(body.get("path") or ""))
        access, _ = await asyncio.to_thread(request.app[MATERIALS].access_for, user, info.path)
        if access not in ("owner", "edit"):
            return web.json_response({"error": "You have view-only access to this material."}, status=403)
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


def _annotation_write_target(request: web.Request, user: User, ann_id: int) -> tuple[str, int | None]:
    """Check whether USER may change ANN_ID: ('ok', target_user_id), ('forbidden', None), or ('missing', None)."""
    ann = request.app[ANNOTATIONS].get(ann_id)
    if ann is None:
        return "missing", None
    access, _ = request.app[MATERIALS].access_for(user, ann.path)
    if access is None:
        return "missing", None
    if access == "view":
        return "forbidden", None
    if access == "edit" and ann.user_id != user.id:
        return "forbidden", None
    return "ok", ann.user_id


async def api_annotations_update(request: web.Request) -> web.Response:
    user = require_materials(request)
    body = await _annotation_json(request)
    state, target_uid = await asyncio.to_thread(_annotation_write_target, request, user, _annotation_id(request))
    if state == "missing":
        return web.json_response({"error": "no such annotation"}, status=404)
    if state == "forbidden":
        return web.json_response({"error": "You have view-only access to this material."}, status=403)
    try:
        ann = await asyncio.to_thread(
            lambda: request.app[ANNOTATIONS].update(
                _annotation_id(request), user_id=target_uid, color=body.get("color"), note=body.get("note")
            )
        )
    except AnnotationError as exc:
        return _annotation_error(exc)
    return web.json_response({"ok": True, "annotation": ann.public()})


async def api_annotations_delete(request: web.Request) -> web.Response:
    user = require_materials(request)
    state, target_uid = await asyncio.to_thread(_annotation_write_target, request, user, _annotation_id(request))
    if state == "missing":
        return web.json_response({"error": "no such annotation"}, status=404)
    if state == "forbidden":
        return web.json_response({"error": "You have view-only access to this material."}, status=403)
    if not await asyncio.to_thread(lambda: request.app[ANNOTATIONS].delete(_annotation_id(request), user_id=target_uid)):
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
        text=render("board.html", user=user, can_edit="true"),  # it is their own
        content_type="text/html",
    )


def _board_error(exc: BoardError) -> web.Response:
    return web.json_response({"error": str(exc)}, status=400)


async def _board_json(request: web.Request) -> dict:
    try:
        body = json.loads(await _read_capped(request, MAX_BODY_BYTES + board_mod.MAX_DETAIL_BYTES + 65536))
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text=json.dumps({"error": "JSON object body required"}), content_type="application/json")
    return body


def _jobs(request: web.Request, store: BoardStore):
    from homebase.jobs import Jobs
    return Jobs(store, request.app[CFG])


async def api_board_list(request: web.Request) -> web.Response:
    store = own_board(request)
    q = request.query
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
                    audience=q.get("audience") or "board",
                ),
                store.facets(),
            )
        )
    except (BoardError, ValueError) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    from homebase.talk import masked
    items = [t.public() for t in threads]
    if items:
        def project_links():
            slots = ",".join("?" for _ in items)
            with store.db.connect() as conn:
                handles = store._handles(conn)
                rows = conn.execute(f"""SELECT p.id,p.thread,p.lead,p.finished,
                    (SELECT group_concat(m.bot,',') FROM talk_members m WHERE m.project=p.id) AS bots,
                    (SELECT count(*) FROM talk_chats c WHERE c.project=p.id AND c.archived IS NULL) AS open_chats,
                    (SELECT c.id FROM talk_chats c WHERE c.project=p.id
                     ORDER BY c.archived IS NOT NULL,c.id DESC LIMIT 1) AS chat
                    FROM talk_projects p WHERE p.id>1 AND p.thread IN ({slots})""",
                                    [item["id"] for item in items])
                return {
                    row["thread"]: {
                        "id": row["id"],
                        "finished": bool(row["finished"]),
                        "lead": masked(handles.get(row["lead"], row["lead"])),
                        "bots": sorted(masked(handles.get(b, b)) for b in (row["bots"].split(",") if row["bots"] else [])),
                        "open_chats": int(row["open_chats"] or 0),
                        "chat": row["chat"],
                    }
                    for row in rows
                }

        from homebase.jobs import Jobs
        projects = await asyncio.to_thread(project_links)
        running = await asyncio.to_thread(Jobs(store).views, [item["id"] for item in items])
        for item in items:
            if item["id"] in projects:
                item["project"] = projects[item["id"]]
            if item["id"] in running:
                item["job"] = running[item["id"]]
    for item in items:
        if item["audience"] == "bots":
            for post in (item, *item["replies"]):
                for record in (post, *post["versions"]):
                    for key in ("title", "body", "done_note"):
                        if key in record:
                            record[key] = masked(record[key])
    return web.json_response({"threads": items, "me": board_mod.owner(), **facets})


async def api_board_mentionables(request: web.Request) -> web.Response:
    """Handles the composer offers after @ (the mentions allowlist); [] when pings are off."""
    store = own_board(request)
    entries = mentionables(store.mentions)
    known = {entry["handle"] for entry in entries}
    with store.db.connect() as conn:
        for row in conn.execute("SELECT handle FROM bot_profiles ORDER BY handle"):
            if row[0] not in known:
                entries.append({"handle": row[0], "label": row[0], "kind": "poll"})
    return web.json_response(entries)


async def api_board_post(request: web.Request) -> web.Response:
    store = own_board(request)
    body = await _board_json(request)
    command = str(body.get("body", "")).strip().lower()
    if store is request.app[BOARD] and body.get("reply_to") and (command == "deployed" or command.startswith(("deployed chat ", "lead @"))):
        require_setup_owner(request)
    if "author" in body:  # posts from this page are always the owner's; nobody picks their author
        return _board_error(BoardError("author is set by the server and cannot be supplied."))
    if body.get("job") is not None:
        own_talk(request)
        return await _post_job(request, store, body)
    try:
        post = await asyncio.to_thread(
            lambda: store.post(
                board_mod.OWNER, body.get("channel"), body.get("title"), body.get("body"), body.get("tags"), body.get("reply_to"),
                via="web", audience=body.get("audience"), detail=body.get("detail"),
            )
        )
    except BoardError as exc:
        return _board_error(exc)
    return web.json_response({"ok": True, "post": post.public()}, status=201)


async def _post_job(request: web.Request, store: BoardStore, body: dict) -> web.Response:
    """A new post whose steps are ticked: the post, its project and its first step are saved together."""
    from homebase.jobs import Effects
    jobs, job = _jobs(request, store), body["job"]

    def start():
        if body.get("reply_to") or body.get("audience") not in (None, "board"):
            raise ValueError("Only a new board post can run as a job.")
        if not isinstance(job, dict) or set(job) - {"steps", "wait_for_ok", "two_checks", "quick"}:
            raise ValueError("A job is {steps, wait_for_ok, two_checks, quick}.")
        wait, two, quick = (job.get(k, False) for k in ("wait_for_ok", "two_checks", "quick"))
        if not all(isinstance(v, bool) for v in (wait, two, quick)):
            raise ValueError("wait_for_ok, two_checks and quick are true or false.")
        steps, inv = jobs.prepare(job.get("steps"), wait_for_ok=wait, two_checks=two)
        fx = Effects()
        post = store.post(board_mod.OWNER, body.get("channel"), body.get("title"), body.get("body"), body.get("tags"), via="web",
                          detail=body.get("detail"),
                          also=lambda conn, row: jobs.start_on_thread(conn, row["id"], steps, inv, fx, wait_for_ok=wait, quick=quick))
        jobs.announce(fx)
        return post

    try:
        post = await asyncio.to_thread(start)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "post": post.public()}, status=201)


async def api_board_job_bots(request: web.Request) -> web.Response:
    """The bots a job's step can go to, and what the page's job buttons send back in X-Bot-CSRF."""
    from homebase.bots_web import BOT_CONTROLLERS
    store = own_board(request)

    def read():
        locked = {}
        if store is request.app[BOARD]:
            for ctrl in request.app.get(BOT_CONTROLLERS, ()):
                locked.update({b["handle"]: "Model locked in run.sh" for b in ctrl.list_bots({}) if b.get("config_locked")})
        return _jobs(request, store).choices(locked)

    return web.json_response({"bots": await asyncio.to_thread(read), "ranked": store is request.app[BOARD], "csrf": page_csrf(request)},
                             headers={"Cache-Control": "private, no-store"})


async def api_board_job_recommend(request: web.Request) -> web.Response:
    """The bots the owner's ranking gives the steps ticked so far in a new post. Saves nothing."""
    store = own_talk(request)
    body = await _board_json(request)
    try:
        if set(body) - {"steps", "two_checks", "quick"} or not all(isinstance(body.get(k, False), bool) for k in ("two_checks", "quick")):
            raise ValueError("Give steps, two_checks and quick.")
        found = await asyncio.to_thread(lambda: _jobs(request, store).recommended(
            body.get("steps"), two_checks=body.get("two_checks", False), quick=body.get("quick", False)))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"steps": found})


async def api_board_job(request: web.Request) -> web.Response:
    """The owner's buttons on a job post: its steps, the OK on the plan, two failed checks, and Rebuild on live."""
    store = own_talk(request)
    body, thread, action = await _board_json(request), _post_id(request), request.match_info["action"]
    jobs = _jobs(request, store)
    fields = {"steps": {"steps", "wait_for_ok", "two_checks"}, "ok": {"changes"}, "escalated": {"action"},
              "rebuild": {"skip_check"}}.get(action)
    if fields is None:
        raise web.HTTPNotFound(text=json.dumps({"error": "no such action"}), content_type="application/json")

    def act():
        if set(body) - fields:
            raise ValueError("Unknown field.")
        if action == "steps":
            return jobs.set_steps(None, thread=thread, as_owner=True, **body)
        if action == "ok":
            return jobs.approve_plan(thread, body.get("changes") or "")
        if action == "escalated":
            return jobs.after_failed_checks(thread, body.get("action"))
        return jobs.rebuild(thread, skip_check=body.get("skip_check") is True)

    try:
        return web.json_response({"ok": True, "job": await asyncio.to_thread(act)})
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)


async def api_board_job_step(request: web.Request) -> web.Response:
    """The owner changes one step's bot, model or effort. An empty bot lets Homebase pick."""
    store = own_talk(request)
    body, thread = await _board_json(request), _post_id(request)
    try:
        if not body or set(body) - {"bot", "model", "effort"} or not all(isinstance(v, str) for v in body.values()):
            raise ValueError("Change bot, model or effort.")
        job = await asyncio.to_thread(lambda: _jobs(request, store).change_step(
            thread, int(request.match_info["step_id"]), **body))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "job": job})


def _post_id(request: web.Request) -> int:
    try:
        return int(request.match_info["post_id"])
    except ValueError:
        raise web.HTTPNotFound(text=json.dumps({"error": "no such post"}), content_type="application/json") from None


async def api_board_update(request: web.Request) -> web.Response:
    store = own_board(request)
    body = await _board_json(request)
    pinned = body.get("pinned")
    if pinned is not None and not isinstance(pinned, bool):
        return web.json_response({"error": "pinned must be true or false"}, status=400)
    try:
        if "title" in body or "body" in body:
            if set(body) - {"title", "body"}:
                raise BoardError("Edit title or body in a separate request.")
            post = await asyncio.to_thread(store.edit, _post_id(request), by=board_mod.OWNER,
                                           title=body.get("title"), body=body.get("body"))
        else:
            post = await asyncio.to_thread(store.update, _post_id(request),
                                           status=body.get("status"), pinned=pinned,
                                           audience=body.get("audience"), by=board_mod.OWNER, as_owner=True)
    except BoardError as exc:
        return _board_error(exc)
    return web.json_response({"ok": True, "post": post.public()})


async def api_board_delete(request: web.Request) -> web.Response:
    store = own_board(request)
    if not await asyncio.to_thread(lambda: store.delete(_post_id(request), by=board_mod.OWNER)):
        return web.json_response({"error": "no such post"}, status=404)
    return web.json_response({"ok": True})


async def api_board_image_upload(request: web.Request) -> web.Response:
    """An image pasted or dropped into a post on /board (raw bytes); the page links it in the markdown."""
    store = own_board(request)
    try:
        data = await _read_capped(request, board_images.MAX_UPLOAD_BYTES)
        image_id = await asyncio.to_thread(board_images.add, store.db, data, board_mod.OWNER)
    except web.HTTPRequestEntityTooLarge:
        return web.json_response({"error": f"Images can be up to {board_images.MAX_UPLOAD_BYTES // (1024 * 1024)} MB."}, status=413)
    except board_images.ImageError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "id": image_id, "url": board_images.URL_PREFIX + image_id}, status=201)


async def api_board_talk(request: web.Request) -> web.Response:
    from homebase.talk import owner_delivery_status, owner_view
    store = own_board(request)
    try:
        chat, before = (int(request.query.get(k, "0")) or None for k in ("chat","before"))
        scope = request.query.get("archived")
        archived = None if scope not in ("0", "1") else scope == "1"
        data = await asyncio.to_thread(owner_view, store.db, chat, before, request.query.get("q","")[:200], archived)
        home = store is request.app[BOARD]  # only the hub owner's bots run here or are woken by a webhook
        if home and chat and not request.query.get("q", ""):
            data["delivery"] = await asyncio.to_thread(owner_delivery_status, request.app, chat, data.get("handles"))
        from homebase.talk import _webhook_allow
        data["webhook_allow"] = sorted(_webhook_allow(request.app)) if home else []
    except (ValueError, OverflowError):
        raise web.HTTPBadRequest(text="Invalid chat or cursor.") from None
    data["csrf"] = page_csrf(request)
    return web.json_response(data, headers={"Cache-Control":"private, no-store"})


async def api_board_project_bots(request: web.Request) -> web.Response:
    from homebase.talk import masked, update_project_bots

    store = own_board(request)
    body = await _board_json(request)
    if set(body) - {"add", "remove"}:
        return _board_error(BoardError("Use add and remove to change project bots."))

    def update():
        with store.db.transaction() as conn:
            res = update_project_bots(conn, board_mod.OWNER, int(request.match_info["project_id"]),
                                      body.get("add", []), body.get("remove", []), store.mentions, as_owner=True)
            handles = store._handles(conn)
            res["bots"] = sorted(masked(handles.get(b, b)) for b in res["bots"])
            return res

    try:
        return web.json_response(await asyncio.to_thread(update))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)


async def api_board_talk_send(request: web.Request) -> web.Response:
    from homebase.talk import notify_app, owner_delivery_status, send_owner
    try:
        store = own_talk(request)
    except web.HTTPUnauthorized:
        raise web.HTTPForbidden(
            text=json.dumps({"error": "Sign in to write here."}),
            content_type="application/json",
        ) from None
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body."}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "Expected a JSON object."}, status=400)
    chat = payload.get("chat")
    if type(chat) is not int or chat < 1 or chat >= 2**53:
        return web.json_response({"error": "Invalid chat."}, status=400)
    parent = payload.get("reply_to")
    if parent is not None and (type(parent) is not int or parent < 1 or parent >= 2**53):
        return web.json_response({"error": "Invalid reply_to."}, status=400)
    text = payload.get("text")
    request_id = payload.get("request_id")
    def _do_send():
        with store.db.transaction() as conn:
            return send_owner(conn, chat, text, request=request_id, parent=parent, notifier=store.mentions)
    try:
        result = await asyncio.to_thread(_do_send)
    except ValueError as exc:
        msg = str(exc)
        status = 409 if msg == "Request ID in use." else 400
        return web.json_response({"error": msg}, status=status)
    delivery = None
    if store is request.app[BOARD]:
        if not result.get("duplicate"):
            await asyncio.to_thread(notify_app, request.app, result["message"])
        delivery = await asyncio.to_thread(owner_delivery_status, request.app, chat)
    result["delivery"] = delivery
    result["ok"] = True
    return web.json_response(
        result,
        status=200 if result.get("duplicate") else 201,
        headers={"Cache-Control": "private, no-store"},
    )


async def api_board_talk_reads(request: web.Request) -> web.Response:
    """The owner's page says which messages it showed them."""
    from homebase.talk import mark_owner_read
    store = own_talk(request)
    try:
        payload = await request.json()
    except Exception:
        payload = None
    chat, messages = (payload.get("chat"), payload.get("messages")) if isinstance(payload, dict) else (None, None)
    numbers = [chat, *messages] if isinstance(messages, list) and len(messages) <= 200 else [None]
    if not all(type(n) is int and 0 < n < 2**53 for n in numbers):
        return web.json_response({"error": "Expected a chat and up to 200 message numbers."}, status=400)

    def _do_mark():
        with store.db.transaction() as conn:
            mark_owner_read(conn, chat, messages)

    await asyncio.to_thread(_do_mark)
    return web.json_response({"ok": True}, headers={"Cache-Control": "private, no-store"})


def _talk_chat_id(request: web.Request) -> int:
    try:
        chat = int(request.match_info["chat_id"])
    except ValueError:
        raise web.HTTPNotFound(text=json.dumps({"error": "No such chat."}), content_type="application/json") from None
    if not 0 < chat < 2**53:
        raise web.HTTPNotFound(text=json.dumps({"error": "No such chat."}), content_type="application/json")
    return chat


async def api_board_talk_archive(request: web.Request) -> web.Response:
    """The owner's three-dots menu: archive one Bot talk chat."""
    from homebase.talk import owner_archive_chat
    store = own_talk(request)
    chat = _talk_chat_id(request)

    def _do():
        with store.db.transaction() as conn:
            return owner_archive_chat(conn, chat)

    try:
        result = await asyncio.to_thread(_do)
    except LookupError as exc:
        return web.json_response({"error": str(exc)}, status=404)
    result["ok"] = True
    return web.json_response(result, headers={"Cache-Control": "private, no-store"})


async def api_board_talk_withdraw(request: web.Request) -> web.Response:
    """Owner-only: withdraw an unread message sent by the owner."""
    from homebase.talk import withdraw_in_db
    store = own_talk(request)
    try:
        mid = int(request.match_info["message_id"])
    except ValueError:
        return web.json_response({"error": "No such message."}, status=404)
    if not 0 < mid < 2**53:
        return web.json_response({"error": "No such message."}, status=404)

    def _do():
        return withdraw_in_db(store.db, board_mod.OWNER, mid, as_owner=True, notifier=store.mentions)

    try:
        result = await asyncio.to_thread(_do)
    except LookupError as exc:
        return web.json_response({"error": str(exc)}, status=404)
    except ValueError as exc:
        msg = str(exc)
        status = 403 if "only withdraw your own" in msg else 409
        return web.json_response({"error": msg}, status=status)
    result["ok"] = True
    return web.json_response(result, headers={"Cache-Control": "private, no-store"})


async def api_board_talk_delete(request: web.Request) -> web.Response:
    """The owner's three-dots menu: permanently delete one Bot talk chat and its messages."""
    from homebase.talk import owner_delete_chat
    store = own_talk(request)
    chat = _talk_chat_id(request)

    def _do():
        with store.db.transaction() as conn:
            return owner_delete_chat(conn, chat)

    try:
        result = await asyncio.to_thread(_do)
    except LookupError as exc:
        return web.json_response({"error": str(exc)}, status=404)
    result["ok"] = True
    return web.json_response(result, headers={"Cache-Control": "private, no-store"})


async def api_board_scoreboard(request: web.Request) -> web.Response:
    data = await asyncio.to_thread(own_board(request).scoreboard)
    return web.json_response(data)


async def api_board_detail(request: web.Request) -> web.Response:
    store = own_board(request)
    q = request.query
    try:
        page = await asyncio.to_thread(
            lambda: store.get_detail(
                _post_id(request),
                offset=int(q.get("offset") or 0),
                limit=int(q.get("limit") or board_mod.DEFAULT_DETAIL_PAGE),
            )
        )
    except (BoardError, ValueError) as exc:
        return web.json_response({"error": str(exc)}, status=404 if "No post" in str(exc) or "no attached" in str(exc) else 400)
    if page["audience"] == "bots":
        from homebase.talk import masked
        page["title"], page["text"] = masked(page["title"]), masked(page["text"])
    return web.json_response(page)


async def page_board_detail(request: web.Request) -> web.Response:
    user, store = require_area(request, "board"), own_board(request)
    pid = _post_id(request)
    def _load_full():
        first = store.get_detail(pid, offset=0, limit=board_mod.MAX_DETAIL_PAGE)
        chunks = [first["text"]]
        nxt = first["next_offset"]
        while nxt is not None:
            pg = store.get_detail(pid, offset=nxt, limit=board_mod.MAX_DETAIL_PAGE)
            chunks.append(pg["text"])
            nxt = pg["next_offset"]
        first["text"] = "".join(chunks)
        if first["audience"] == "bots":
            from homebase.talk import masked
            first["title"], first["text"] = masked(first["title"]), masked(first["text"])
        return first
    try:
        page = await asyncio.to_thread(_load_full)
    except BoardError as exc:
        raise web.HTTPNotFound(text=str(exc)) from None
    size_kb = f"{round(page['total_bytes'] / 1024)} KB" if page["total_bytes"] >= 1024 else f"{page['total_bytes']} B"
    back = "/board?tab=bots#post-" + str(pid) if page["audience"] == "bots" else "/board#post-" + str(pid)
    doc = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Post #{pid} detail — homebase</title>"
        "<link rel='stylesheet' href='/static/app.css'>"
        "<link rel='stylesheet' href='/static/layout.css'>"
        "<link rel='stylesheet' href='/static/look.css'>"
        f"<script src='/static/theme.js'></script></head><body>{hub_header(user)}"
        "<main class='page'>"
        f"<p class='crumbs'><a href='{back}'>← Back to post #{pid}</a></p>"
        f"<h1>{html.escape(page['title'])}</h1>"
        f"<p class='lede'>The full detail of post #{pid} by {html.escape(page['author'])}, {size_kb}</p>"
        f"<pre class='detail-pre'>{html.escape(page['text'])}</pre>"
        "</main></body></html>"
    )
    return web.Response(text=doc, content_type="text/html")


async def board_image(request: web.Request) -> web.Response:
    store = own_board(request)
    found = await asyncio.to_thread(board_images.get, store.db, request.match_info["image_id"])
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


# --------------------------------------------------------------------------- memory (read-only; /handoffs alias kept)


async def page_memory(request: web.Request) -> web.StreamResponse:
    user = current_user(request)
    if user is None:
        raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
    if not user.can("memory"):
        raise web.HTTPForbidden(text="No access to Memory; ask the owner of this hub.")
    return web.Response(
        text=render("memory.html", user=user),
        content_type="text/html",
    )


async def page_bot_handoffs(request: web.Request) -> web.StreamResponse:
    if request.query.get("name"):
        raise web.HTTPFound("/memory?" + request.query_string)
    user = current_user(request)
    if user is None:
        raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
    if not user.can("bot_handoffs"):
        raise web.HTTPForbidden(text="Only the owner can open Bot Handoffs.")
    return web.Response(
        text=render("bot_handoffs.html", user=user),
        content_type="text/html",
    )


page_handoffs = page_bot_handoffs


async def _bh_store(request: web.Request):
    from homebase.bot_handoffs import BotHandoffStore, HandoffConfig
    return BotHandoffStore(request.app[DB], config=HandoffConfig.load_safe(request.app[CFG].handoff_config_file))


async def api_bot_handoffs(request: web.Request) -> web.Response:
    require_area(request, "bot_handoffs")
    store = await _bh_store(request)
    return web.json_response({
        "enabled": await asyncio.to_thread(store.is_enabled),
        "config_error": store.cfg.config_error,
        "config": {
            "offer_timeout_seconds": store.cfg.offer_timeout_seconds,
            "trigger_5h_pct": store.cfg.trigger_5h_pct,
            "trigger_weekly_pct": store.cfg.trigger_weekly_pct,
            "headroom_5h_pct": store.cfg.headroom_5h_pct,
            "headroom_weekly_pct": store.cfg.headroom_weekly_pct,
            "max_moves": store.cfg.max_moves,
            "receiver_order": list(store.cfg.receiver_order),
        },
        "holds": await asyncio.to_thread(store.list_holds),
        "pools": await asyncio.to_thread(store.list_pools),
        "handoffs": await asyncio.to_thread(store.list_handoffs, limit=50),
        "drills": await asyncio.to_thread(store.list_drills, limit=10),
    })


async def api_bot_handoff_one(request: web.Request) -> web.Response:
    require_area(request, "bot_handoffs")
    try:
        hid = int(request.match_info["id"])
    except ValueError:
        return web.json_response({"error": "Invalid handoff id."}, status=400)
    store = await _bh_store(request)
    rec = await asyncio.to_thread(store.get_handoff, hid)
    if not rec:
        return web.json_response({"error": f"Handoff #{hid} not found."}, status=404)
    return web.json_response({"handoff": rec, "events": rec.get("events", [])})


async def api_bot_handoffs_toggle(request: web.Request) -> web.Response:
    require_area(request, "bot_handoffs")
    body = await request.json()
    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
        return web.json_response({"error": "Expected boolean 'enabled'."}, status=400)
    store = await _bh_store(request)
    val = await asyncio.to_thread(store.set_enabled, body["enabled"])
    return web.json_response({"enabled": val})


async def api_bot_handoffs_hold(request: web.Request) -> web.Response:
    from homebase.bot_handoffs import HandoffWorkError
    require_area(request, "bot_handoffs")
    body = await request.json()
    if not isinstance(body, dict) or not body.get("handle") or not isinstance(body.get("held"), bool):
        return web.json_response({"error": "Expected 'handle' (string) and 'held' (boolean)."}, status=400)
    store = await _bh_store(request)
    try:
        res = await asyncio.to_thread(store.set_held, str(body["handle"]), body["held"], reason=str(body.get("reason") or ""))
    except HandoffWorkError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response(res)


async def api_bot_handoffs_drill(request: web.Request) -> web.Response:
    from homebase.bot_handoffs import HandoffWorkError
    require_area(request, "bot_handoffs")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    store = await _bh_store(request)
    from_bot = str(body.get("from_bot") or "")
    to_bot = str(body.get("to_bot") or "")
    if not from_bot or not to_bot:
        try:
            picked_from, picked_to = await asyncio.to_thread(store.pick_drill_bots)
        except HandoffWorkError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        from_bot = from_bot or picked_from
        to_bot = to_bot or picked_to
    try:
        # Item 12: Default to the real queued runner path (queue_only=True); never fake-accept on the hub
        # unless the caller explicitly requests instant=True / queue_only=False.
        queue_only = body.get("queue_only", not bool(body.get("instant", False)))
        if queue_only:
            out = await asyncio.to_thread(store.queue_drill, from_bot=from_bot, to_bot=to_bot)
        else:
            out = await asyncio.to_thread(store.run_drill, from_bot=from_bot, to_bot=to_bot)
    except (HandoffWorkError, ValueError) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response(out)


def _handoff_error(exc: Exception) -> web.Response:
    msg = str(exc)
    return web.json_response({"error": msg}, status=404 if ("no handoff named" in msg or "no memory named" in msg) else 400)


async def api_memory(request: web.Request) -> web.Response:
    from homebase.handoffs import HandoffStore

    found = await asyncio.to_thread(HandoffStore(own_board(request, "memory").db).list, "all")
    items = [h.as_dict(summary=False) for h in found]
    return web.json_response({"memories": items, "handoffs": items})


api_handoffs = api_memory


async def api_memory_item(request: web.Request) -> web.Response:
    from homebase.handoffs import HandoffError, HandoffStore

    store = HandoffStore(own_board(request, "memory").db)
    name = request.match_info["name"]
    try:
        handoff, _ = await asyncio.to_thread(store.get, name)
        backups = await asyncio.to_thread(store.backups, name)
    except HandoffError as exc:
        return _handoff_error(exc)
    item = handoff.as_dict()
    return web.json_response({"memory": item, "handoff": item, "backups": backups})


api_handoff = api_memory_item


async def api_memory_archive(request: web.Request) -> web.Response:
    from homebase.handoffs import HandoffError, HandoffStore

    store = HandoffStore(own_board(request, "memory").db)
    try:
        from_seq = int(request.query.get("from_seq", "1"))
        entries, next_seq = await asyncio.to_thread(store.archive, request.match_info["name"],
                                                    from_seq, 100, 512 * 1024)
    except ValueError as exc:  # HandoffError is a ValueError, and so is a bad from_seq
        return _handoff_error(exc)
    return web.json_response({"entries": [e.as_dict() for e in entries], "next_seq": next_seq})


api_handoff_archive = api_memory_archive


# --------------------------------------------------------------------------- access (admin only)


async def page_connect(request: web.Request) -> web.StreamResponse:
    user = current_user(request)
    if user is None:
        raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
    if user.is_home:  # their own AI apps and bots are there
        raise web.HTTPFound("/bots")
    # With Connect AI apps off, a person still sees and removes their own connections here.
    return web.Response(text=render("connect.html", user=user), content_type="text/html")


def _connecting(request: web.Request, *, connect: bool = True) -> User:
    """The signed-in account, for its own connections. The hub owner's GitHub is a setting of the hub.
    Connecting needs Connect AI apps; seeing and removing one's own connections only needs signing in."""
    user = require_area(request, "ai_apps") if connect else require_user(request)
    if user.is_home:
        raise web.HTTPForbidden(text=json.dumps({"error": "The hub owner's own GitHub is a setting of the hub."}),
                                content_type="application/json")
    return user


def _connected(app: web.Application, user: User) -> dict:
    """What the Connect AI apps page shows: the account's own apps (its bots) and logins, and where Claude connects."""
    cfg, tokens = app[CFG], mcp_access.tokens(app[DB], user.id)
    found = {name: connections.load(cfg, user, name) for name in connections.SERVICES}
    # A plugin answers Claude's sign-in at /mcp/connect. It takes no admins but the hub's owner, by another way.
    sign_in = any(r.canonical == "/mcp/connect" for r in app.router.resources())
    enabled = user.can("ai_apps")
    return {
        "enabled": enabled,
        "services": {name: {"login": c.login, "since": c.since} if c else None for name, c in found.items()},
        "address": f"{cfg.mcp_public_url}/mcp" if enabled and cfg.mcp_public_url and sign_in and not user.is_admin else None,
        "admin": user.is_admin,
        "apps": [{"kind": "oauth", "id": c["client_id"], "name": c["name"], "app": c["client_name"], "since": c["created_at"]}
                 for c in tokens["oauth"]]
        + [{"kind": "token", "id": t["name"], "name": t["name"], "app": "", "since": t["created_at"]} for t in tokens["api"]],
    }


async def api_connect(request: web.Request) -> web.Response:
    user = _connecting(request, connect=False)
    return web.json_response(await asyncio.to_thread(_connected, request.app, user))


async def api_connect_sign_out(request: web.Request) -> web.Response:
    """Sign out one of the account's own apps."""
    user, body, db = _connecting(request, connect=False), await _board_json(request), request.app[DB]
    sign_out = {"oauth": mcp_access.revoke_oauth, "token": mcp_access.revoke_token}.get(str(body.get("kind")))
    if sign_out is None or not await asyncio.to_thread(sign_out, db, user.id, str(body.get("id") or "")):
        return web.json_response({"error": "You have no such app."}, status=404)
    return web.json_response(await asyncio.to_thread(_connected, request.app, user))


async def api_connect_service(request: web.Request) -> web.Response:
    """Save the account's own login at a service, once that service has said whose it is."""
    from homebase.mcp_tools import github

    user, cfg = _connecting(request), request.app[CFG]
    service, body = request.match_info["service"], await _board_json(request)
    if service not in connections.SERVICES:
        raise web.HTTPNotFound(text=json.dumps({"error": "Unknown service."}), content_type="application/json")

    def connect() -> dict:
        token = connections.check_token(service, body.get("token"))
        connections.save(cfg, user, service, token, github.login_of(token))
        return _connected(request.app, user)

    try:
        return web.json_response(await asyncio.to_thread(connect))
    except (connections.ConnectionProblem, github.GitHubError) as exc:
        return web.json_response({"error": str(exc)}, status=400)


async def api_disconnect_service(request: web.Request) -> web.Response:
    user, cfg = _connecting(request, connect=False), request.app[CFG]
    if request.match_info["service"] not in connections.SERVICES:
        raise web.HTTPNotFound(text=json.dumps({"error": "Unknown service."}), content_type="application/json")
    await asyncio.to_thread(connections.remove, cfg, user, request.match_info["service"])
    return web.json_response(await asyncio.to_thread(_connected, request.app, user))


async def page_access(request: web.Request) -> web.StreamResponse:
    user = current_user(request)
    if user is None:
        raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
    if not user.is_admin:
        raise web.HTTPForbidden(text="The Access page is open to the admin account only.")
    return web.Response(
        text=render("access.html", user=user),
        content_type="text/html",
    )


def _own_apps_only(app: web.Application, user: User) -> bool:
    """An admin's apps, and the hub owner's whatever their role, are nobody else's to see or remove on the Access page."""
    return user.is_admin or app[SPACES].is_home(user)


def _mcp_access(app: web.Application, users) -> dict:
    """The Access page's connected AI apps: each ordinary account's connections and tokens, and what is still off for
    it from before Connect AI apps was one switch (mcp_access.py)."""
    db, users = app[DB], [u for u in users if not _own_apps_only(app, u)]
    withheld = mcp_access.withheld(db)
    return {
        "withheld": {u.username: withheld[u.id] for u in users if u.id in withheld},
        "tokens": {u.username: mcp_access.tokens(db, u.id) for u in users},
    }


async def api_access(request: web.Request) -> web.Response:
    viewer = require_admin(request)
    auth = request.app[AUTH]
    users, invites = await asyncio.to_thread(lambda: (auth.list_users(), auth.list_invites()))
    mcp = await asyncio.to_thread(_mcp_access, request.app, users) if request.app[CFG].mcp_enabled else None
    return web.json_response({
        # What is the hub owner's to give (their computer, their model) isn't another admin's to turn on.
        "areas": [a.as_dict() | ({"grantable": False} if a.owner_gives and not viewer.is_home else {}) for a in tabs.all_areas()],
        "ai": [a.id for a in tabs.all_areas() if a.ai],
        "owner_gives": sorted(tabs.OWNER_GIVES),
        "home": viewer.is_home,
        "users": [{"username": u.username, "is_admin": u.is_admin, "access": sorted(u.access),
                   "is_home": request.app[SPACES].is_home(u), "created_at": u.created_at} for u in users],
        "invites": invites,
        "mcp": mcp,
    })


def _access_account(request: web.Request) -> User:
    user = request.app[AUTH].get_user_by_name(request.match_info["username"])
    if user is None:
        raise web.HTTPNotFound(text=json.dumps({"error": "No such user."}), content_type="application/json")
    return user


async def api_access_mcp_revoke(request: web.Request) -> web.Response:
    """Sign out one of an ordinary account's OAuth connections, or delete one of its agent tokens."""
    require_admin(request)
    body = await _board_json(request)
    user = _access_account(request)
    if await asyncio.to_thread(_own_apps_only, request.app, user):
        return web.json_response({"error": "Only that account can remove its own apps."}, status=403)
    db = request.app[DB]
    if body.get("kind") == "oauth":
        removed = await asyncio.to_thread(mcp_access.revoke_oauth, db, user.id, str(body.get("client_id") or ""))
    elif body.get("kind") == "token":
        removed = await asyncio.to_thread(mcp_access.revoke_token, db, user.id, str(body.get("name") or ""))
    else:
        return web.json_response({"error": "kind must be oauth or token"}, status=400)
    if not removed:
        return web.json_response({"error": "That account has no such connection or token."}, status=404)
    return web.json_response({"ok": True, "tokens": await asyncio.to_thread(mcp_access.tokens, db, user.id)})


async def api_access_update(request: web.Request) -> web.Response:
    viewer = require_admin(request)
    body = await _board_json(request)
    area, allowed = str(body.get("area") or ""), body.get("allowed") is True
    user = _access_account(request)
    if area in tabs.OWNER_GIVES:
        _only_the_owner_gives(viewer)
    if user.is_admin and (user.id == viewer.id or area not in tabs.OWNER_GIVES):
        return web.json_response({"error": "The admin has every area."}, status=400)
    try:
        user = await asyncio.to_thread(request.app[AUTH].set_access, request.match_info["username"], area, allowed)
    except AuthError as exc:
        return web.json_response({"error": exc.message}, status=exc.status)
    return web.json_response({"ok": True, "access": sorted(user.access)})


def _only_the_owner_gives(viewer: User) -> None:
    if not viewer.is_home:
        raise web.HTTPForbidden(text=json.dumps({"error": "Only the owner of this hub can share their computer or model."}),
                                content_type="application/json")


async def api_invite_create(request: web.Request) -> web.Response:
    viewer = require_admin(request)
    body = await _board_json(request)
    access = body.get("access") or []
    if not isinstance(access, list):
        return web.json_response({"error": "access must be a list"}, status=400)
    if tabs.OWNER_GIVES.intersection(str(a) for a in access):
        _only_the_owner_gives(viewer)
    try:
        token = await asyncio.to_thread(request.app[AUTH].create_invite, [str(a) for a in access])
    except AuthError as exc:
        return web.json_response({"error": exc.message}, status=exc.status)
    url = f"{request.scheme}://{request.host}/signup?invite={token}"
    return web.json_response({"ok": True, "url": url}, status=201)


# --------------------------------------------------------------------------- tools


_TOOL_PATH = re.compile(r"^/(?:t|api/tools|api/chat)/([^/]+)(?:/|$)")


def admin_only_gate(request: web.Request, user: User | None, tools: list[Tool]) -> None:
    """An admin_only tool is the admin's alone on every path that names it: the whole /t/<id> mount (routes an app
    adapter registered itself included, whatever they check) and /api/tools/<id>/, /api/chat/<id>/. Runs in the
    guard middleware, before any handler; other tools are left to their handlers as before."""
    for path in {request.path, unquote(request.raw_path.split("?", 1)[0])}:
        m = _TOOL_PATH.match(path)
        tool = get_tool(tools, m.group(1)) if m else None
        if tool is None or not tool.admin_only:
            continue
        if user is None:
            if path.startswith("/t/") and request.method in ("GET", "HEAD"):
                raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
            raise web.HTTPUnauthorized(text=json.dumps({"error": "login required"}), content_type="application/json")
        if not tool.visible_to(user):
            raise web.HTTPForbidden(text="This tool is the hub owner's only.")


def _require_tool(request: web.Request, user: User) -> Tool:
    tool = get_tool(request.app[TOOLS], request.match_info["tool_id"])
    if tool is None:
        raise web.HTTPNotFound(text=json.dumps({"error": "unknown tool"}), content_type="application/json")
    if not tool.visible_to(user):
        raise web.HTTPForbidden(text=json.dumps({"error": "no access to this tool"}), content_type="application/json")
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
    if not tool.visible_to(user):
        raise web.HTTPForbidden(text="This tool is the hub owner's only.")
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
        if not tool.visible_to(user):
            raise web.HTTPForbidden(text="This tool is the hub owner's only.")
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
    from homebase.mcp_tools import github

    github.capture_token_from_env()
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

    board = BoardStore(db)
    spaces = Spaces(cfg, db, board)
    if auth.has_owner() and spaces.home_uid() is None:  # records whose the hub database is, once
        log.warning("spaces: the hub has no single owner yet, so nobody can see the Board, Bot talk and memory in it; "
                    "homebase bots select-owner NAME names one")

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
        user = auth.resolve_session(request.cookies.get(COOKIE_NAME))
        request[REQ_USER] = user = replace(user, is_home=spaces.is_home(user)) if user else None
        tabs.guard(request, user)  # plugin tabs: their paths need their area
        admin_only_gate(request, user, request.app[TOOLS])
        with spaces.acting(user):  # which account's Board, Bot talk and memory may be opened
            response = await handler(request)
        if not (upgrade or response.prepared):
            add_tool_home_link(request, response)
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
    from homebase.bot_handoffs import BotHandoffStore, HandoffConfig
    _bh_boot = BotHandoffStore(db, config=HandoffConfig.load_safe(cfg.handoff_config_file))
    _bh_boot.seed_default_holds()
    _bh_boot.ensure_adopted_profiles()
    _bh_boot.cleanup_leftover_drills_once()
    app[AUTH] = auth
    app[TOOLS] = tools
    app[NOTES] = notes
    app[MATERIALS] = Materials(db, notes, cfg.materials_quota_mb)
    app[MATERIALS].set_aside_old_chats()  # outside the try: the hub must not serve them if this fails
    try:
        app[MATERIALS].adopt()  # once: what is already there is the hub owner's
        unclaimed = len(app[MATERIALS].unclaimed())
        if unclaimed:
            log.warning("materials: %d file(s) in the Materials folder belong to nobody, so they are hidden; "
                        "homebase-admin materials claim lists them", unclaimed)
        pruned = app[MATERIALS].prune()  # owner rows of files removed outside the hub
        if pruned:
            log.info("materials: dropped %d owner rows for files that no longer exist", pruned)
    except Exception:
        log.exception("materials: checking owner rows failed")
    app[BOARD] = board
    app[SPACES] = spaces
    app[ANNOTATIONS] = AnnotationStore(db)
    setup_chat(app, cfg, notes, app[MATERIALS])
    from homebase import bots_web
    bots_web.routes(app)
    from homebase import activity, bot_photos
    activity.routes(app)
    bot_photos.routes(app)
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
            web.delete("/api/notes/subjects", api_notes_delete_subject),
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
            web.get("/api/notes/accounts", api_notes_accounts),
            web.post("/api/notes/transfer", api_notes_transfer),
            web.get("/api/notes/share-targets", api_notes_share_targets),
            web.get("/api/notes/shares", api_notes_shares_list),
            web.post("/api/notes/shares", api_notes_shares_set),
            web.delete("/api/notes/shares", api_notes_shares_delete),
            web.post("/api/notes/copy", api_notes_copy),
            web.get("/memory", page_memory),
            web.get("/api/memory", api_memory),
            web.get("/api/memory/{name}", api_memory_item),
            web.get("/api/memory/{name}/archive", api_memory_archive),
            web.get("/handoffs", page_bot_handoffs),
            web.get("/api/bot-handoffs", api_bot_handoffs),
            web.get("/api/bot-handoffs/{id}", api_bot_handoff_one),
            web.post("/api/bot-handoffs/toggle", api_bot_handoffs_toggle),
            web.post("/api/bot-handoffs/hold", api_bot_handoffs_hold),
            web.post("/api/bot-handoffs/drill", api_bot_handoffs_drill),
            web.get("/api/handoffs", api_handoffs),
            web.get("/api/handoffs/{name}", api_handoff),
            web.get("/api/handoffs/{name}/archive", api_handoff_archive),
            web.get("/access", page_access),
            web.get("/connect", page_connect),
            web.get("/api/connect", api_connect),
            web.post("/api/connect/apps/sign-out", api_connect_sign_out),
            web.post("/api/connect/{service}", api_connect_service),
            web.delete("/api/connect/{service}", api_disconnect_service),
            web.get("/api/access", api_access),
            web.patch("/api/access/{username}", api_access_update),
            web.post("/api/access/{username}/mcp-revoke", api_access_mcp_revoke),
            web.post("/api/invites", api_invite_create),
            web.get("/board", page_board),
            web.get("/board/detail/{post_id}", page_board_detail),
            web.get("/api/board", api_board_list),
            web.get("/api/board/talk", api_board_talk),
            web.post("/api/board/talk/projects/{project_id}/bots", api_board_project_bots),
            web.post("/api/board/talk/messages", api_board_talk_send),
            web.post("/api/board/talk/reads", api_board_talk_reads),
            web.post("/api/board/talk/chats/{chat_id}/archive", api_board_talk_archive),
            web.post("/api/board/talk/chats/{chat_id}/delete", api_board_talk_delete),
            web.post("/api/board/talk/messages/{message_id}/withdraw", api_board_talk_withdraw),
            web.get("/api/board/scoreboard", api_board_scoreboard),
            web.get("/api/board/{post_id}/detail", api_board_detail),
            web.get("/api/board/mentionables", api_board_mentionables),
            web.post("/api/board", api_board_post),
            web.get("/api/board/job-bots", api_board_job_bots),
            web.post("/api/board/job-recommend", api_board_job_recommend),
            web.patch("/api/board/{post_id}/job/steps/{step_id}", api_board_job_step),
            web.post("/api/board/{post_id}/job/{action}", api_board_job),
            web.post("/api/board/images", api_board_image_upload),
            web.get("/board/images/{image_id}", board_image),
            web.patch("/api/board/{post_id}", api_board_update),
            web.delete("/api/board/{post_id}", api_board_delete),
            web.get("/favicon.ico", favicon_ico),
            web.static("/static", STATIC_DIR),
        ]
    )
    from homebase import approvals_web  # imports from this module, so not at the top

    approvals_web.add_routes(app)
    from homebase import claude_wake

    claude_wake.add_routes(app)
    from homebase import party_games

    party_games.routes(app)
    registry = plugins.load(cfg.plugins, activate=True)
    tabs.all_areas(registry)  # a plugin tab that reuses another's area id fails here, not on a page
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

    async def on_shutdown(app: web.Application) -> None:
        # Before aiohttp closes the sockets, so party sockets can be closed with 1012.
        await party_games.close_all(app)

    quiet_archiver_task: asyncio.Task | None = None
    job_task: asyncio.Task | None = None

    async def _quiet_archiver_loop() -> None:
        from homebase.talk import archive_quiet_chats
        while True:
            await asyncio.sleep(3600)
            try:
                await asyncio.to_thread(
                    spaces.each, lambda store: archive_quiet_chats(store.db, notifier=store.mentions))
            except Exception:
                log.exception("quiet chat archiver failed")

    async def _job_loop() -> None:
        """Start job steps that were waiting for a bot: of this machine, or an app that has connected again."""
        from homebase.jobs import Jobs
        while True:
            await asyncio.sleep(15)
            try:
                await asyncio.to_thread(
                    spaces.each, lambda store: Jobs(store, cfg if store is app[BOARD] else None).tick())
            except Exception:
                log.exception("job tick failed")

    async def on_startup(app: web.Application) -> None:
        nonlocal quiet_archiver_task, job_task
        quiet_archiver_task = asyncio.create_task(_quiet_archiver_loop())
        job_task = asyncio.create_task(_job_loop())

    async def on_cleanup(app: web.Application) -> None:
        for task in (quiet_archiver_task, job_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        await party_games.close_all(app)
        await close_chat(app)
        app[NOTES].close()
        spaces.close()
        app[DB].close()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)
    return app


def _load_env_file() -> None:
    import homebase
    from homebase import envfile
    from homebase.mcp_tools import github

    path = envfile.load()
    homebase._accept_legacy_env()
    github.capture_token_from_env()
    if path is not None:
        log.info("settings from %s", path)


def _started(cfg: Config) -> None:
    """Every listener is up: record this start's paths for the deploy script and admin commands.
    Until that succeeds the hub makes no account libraries or account tokens (paths_recorded)."""
    try:
        written = cfg.write_paths_file()
    except OSError as exc:
        written = None
        log.warning("couldn't write the paths file: %s", exc)
    if written is None:
        log.warning("no paths file (~/.local/state/homebase/%s or a folder above it not yours or writable by "
                    "others): account libraries and account tokens stay off", cfg.instance)
    else:
        log.info("recorded this start's paths in %s", written)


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
        rest = argv[1:]
        action_at = 2 if rest[:1] == ["--database"] else 0
        if rest[action_at:action_at + 1] in (["attach-list"], ["attach"]):
            from homebase import bot_attach

            raise SystemExit(bot_attach.main(rest))
        raise SystemExit(bots.main(rest))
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
    # Held for the hub's whole life, so admin commands that change Materials files refuse while it
    # runs (admin_cli materials copy/move --apply). Waits if one is running right now.
    # One hub per Materials folder: a second one refuses to start.
    instance = hub_lock(cfg.hub_instance_lock_path, wait=False)
    if instance is None:
        raise SystemExit(f"homebase: another hub is running on this Materials folder ({cfg.notes_root}); "
                         "stop it first.")
    held = hub_lock(cfg.hub_lock_path, wait=False, shared=True)
    if held is None:
        log.info("waiting for an admin command or a rollback check that holds %s to finish", cfg.hub_lock_path)
        held = hub_lock(cfg.hub_lock_path, wait=True, shared=True)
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

        mcp_app = make_mcp_app(cfg, app[DB], app[NOTES], app[BOARD], app[MATERIALS], app[SPACES])
        public = f", public as {cfg.mcp_public_url}/mcp" if cfg.mcp_public_url else ""
        urls.append(f"http://{cfg.mcp_bind}:{cfg.mcp_port}/mcp (MCP{public})")
        if cfg.mcp_socket is not None:
            urls.append(f"unix:{cfg.mcp_socket} (MCP socket door)")
    log.info("homebase listening on %s (data=%s)", ", ".join(urls), cfg.data_dir)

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
        _started(cfg)
        # This path does not use web.run_app, so SIGTERM would kill the process
        # before on_shutdown. Catch it and clean up, which saves party rooms.
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                pass
        try:
            await stop.wait()
        finally:
            if mcp_runner is not None:
                await mcp_runner.cleanup()
            await runner.cleanup()

    asyncio.run(serve())


if __name__ == "__main__":
    main()
