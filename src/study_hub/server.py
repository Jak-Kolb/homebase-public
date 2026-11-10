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

from study_hub.auth import Auth, AuthError, User
from study_hub.chat import close_chat, delete_history, get_history, post_chat, setup_chat
from study_hub.config import COOKIE_NAME, Config
from study_hub.proxy_protocol import ProxyProtocolTLSSite
from study_hub.db import Database
from study_hub.static_tool import get_store, put_store, send_static_file
from study_hub.tools import Tool, ToolContext, get_tool, load_tools, resolve_callable

log = logging.getLogger("study_hub")

CFG = web.AppKey("cfg", Config)
DB = web.AppKey("db", Database)
AUTH = web.AppKey("auth", Auth)
TOOLS = web.AppKey("tools", list)
REQ_USER = web.RequestKey("user", User | None)
STATIC_DIR = Path(__file__).resolve().parents[2] / "static"


def current_user(request: web.Request) -> User | None:
    return request.get(REQ_USER)


def require_user(request: web.Request) -> User:
    user = current_user(request)
    if user is None:
        raise web.HTTPUnauthorized(text=json.dumps({"error": "login required"}), content_type="application/json")
    return user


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
    cards = []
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


async def api_chat(request: web.Request) -> web.StreamResponse:
    user = require_user(request)
    tool = _require_tool(request)
    return await post_chat(request, user, tool, request.app[DB], request.app[CFG])


async def api_chat_history(request: web.Request) -> web.Response:
    user = require_user(request)
    tool = _require_tool(request)
    return await get_history(request, user, tool, request.app[DB], request.app[CFG])


async def api_chat_clear(request: web.Request) -> web.Response:
    user = require_user(request)
    tool = _require_tool(request)
    return await delete_history(request, user, tool, request.app[DB])


async def api_health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "service": "study-hub"})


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
    setup_chat(app, cfg)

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
            web.post("/api/chat/{tool_id}", api_chat),
            web.get("/api/chat/{tool_id}/history", api_chat_history),
            web.delete("/api/chat/{tool_id}/history", api_chat_clear),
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
    log.info("study-hub listening on %s (data=%s)", ", ".join(urls), cfg.data_dir)
    if ssl_ctx is None and len(ports) == 1:
        web.run_app(app, host=host, port=port, print=None)
        return

    async def serve() -> None:
        runner = web.AppRunner(app)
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
        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()

    asyncio.run(serve())


if __name__ == "__main__":
    main()
