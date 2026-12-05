"""The local owner's Connect and Disconnect surface for managed sandbox accounts."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import sqlite3

from aiohttp import web

from homebase import approverd_client, bot_lifecycle
from homebase.config import COOKIE_NAME
from homebase.mcp_tools import load_tools


def owner(request):
    from homebase.server import DB, require_admin

    user = require_admin(request)
    with request.app[DB].connect() as conn:
        row = conn.execute("SELECT user_id FROM setup_owner").fetchone()
    if not row or row[0] != user.id:
        raise web.HTTPForbidden(text="The local setup owner manages bots.")
    token = request.cookies.get(COOKIE_NAME, "")
    if not token:
        raise web.HTTPForbidden()
    return hmac.new(token.encode(), b"homebase/bots/v1", hashlib.sha256).hexdigest()


async def page(request):
    from homebase.server import _esc, materials_nav, render, require_admin
    owner(request)
    user = require_admin(request)
    return web.Response(text=render("bots.html", user=user, username=_esc(user.username), materials=materials_nav(user)),
                        content_type="text/html", charset="utf-8")


async def listing(request):
    from homebase.server import DB
    csrf = owner(request)
    return web.json_response({"bots": await asyncio.to_thread(bot_lifecycle.list_managed, request.app[DB]), "csrf": csrf})


async def change(request):
    from homebase.mcp_server import owner_instructions
    from homebase.server import CFG, DB, origin_ok

    if not origin_ok(request) or not hmac.compare_digest(owner(request), request.headers.get("X-Bot-CSRF", "")):
        raise web.HTTPForbidden(text="Refresh the Bots page and retry.")
    cfg, db = request.app[CFG], request.app[DB]
    def call(req):
        return approverd_client.call(cfg.approverd_socket, req, timeout=120)
    try:
        args = await request.json()
        if not isinstance(args, dict):
            raise ValueError("Expected a JSON object.")
        if request.match_info["action"] == "connect":
            if set(args) != {"bots"}:
                raise ValueError("Expected a list of bots.")
            if not cfg.mcp_enabled or str(cfg.mcp_socket) != "/run/homebase/mcp.sock":
                raise ValueError("The sandbox base needs the local MCP socket enabled.")
            await asyncio.to_thread(bot_lifecycle.connect, db, args["bots"], owner_instructions(cfg),
                                    load_tools().values(), call)
        elif request.match_info["action"] in {"start", "stop"}:
            if set(args) != {"generation"}:
                raise ValueError("Choose an existing bot.")
            await asyncio.to_thread(call, {"op": "bot_" + request.match_info["action"],
                                           "generation": args["generation"]})
        elif request.match_info["action"] == "disconnect":
            if set(args) != {"handle", "generation"}:
                raise ValueError("Choose an existing bot to disconnect.")
            await asyncio.to_thread(bot_lifecycle.disconnect, db, args["handle"], args["generation"], call)
        else:
            raise web.HTTPNotFound()
    except (ValueError, TypeError, sqlite3.IntegrityError, approverd_client.ApproverdError, OSError) as exc:
        if isinstance(exc, (ValueError, approverd_client.ApproverdError)):
            message = str(exc)
        else:
            message = "Enrollment could not finish. Review the host status and retry."
        return web.json_response({"error": message}, status=409)
    return web.json_response({"ok": True})


def routes(app):
    app.add_routes([web.get("/bots", page), web.get("/api/bots", listing),
                    web.post("/api/bots/{action:connect|disconnect|start|stop}", change)])
