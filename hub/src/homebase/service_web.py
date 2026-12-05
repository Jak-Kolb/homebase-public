"""The owner's Settings switch for the background service (the same code as `homebase service`)."""
from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Callable

from aiohttp import web

from homebase import service as service_mod

# How the web hub hands over or stops: replaced in tests so the test process never signals itself.
EXIT_SOON = web.AppKey("service_exit_soon", Callable)
SERVICE = web.AppKey("service_factory", Callable)

HANDOVER_DELAY = 1.0


def _exit_soon(delay: float) -> None:
    asyncio.get_running_loop().call_later(delay, os.kill, os.getpid(), signal.SIGINT)


def _svc(request: web.Request) -> service_mod.Service:
    from homebase.server import CFG

    return request.app[SERVICE](request.app[CFG])


async def get_status(request: web.Request) -> web.Response:
    from homebase.server import require_setup_owner

    require_setup_owner(request)
    svc = _svc(request)
    status = await asyncio.to_thread(svc.status)
    return web.json_response({**status, "here": await asyncio.to_thread(svc.runs_this_process)})


async def change(request: web.Request) -> web.Response:
    from homebase.server import require_setup_owner

    require_setup_owner(request)
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="request body must be JSON") from None
    if not isinstance(body, dict) or not isinstance(body.get("on"), bool):
        raise web.HTTPBadRequest(text='expected {"on": true|false}')
    svc = _svc(request)
    here = await asyncio.to_thread(svc.runs_this_process)
    try:
        if body["on"]:
            status = await asyncio.to_thread(svc.on)
            # A hub started in a terminal hands the port to the unit: it exits after answering,
            # and the unit (retrying every few seconds) binds as soon as the port is free.
            handover = not here
            if handover:
                request.app[EXIT_SOON](HANDOVER_DELAY)
        else:
            status = await asyncio.to_thread(svc.off, stop=False)
            handover = False
            if here:  # answer first, then the unit stops (and this process with it)
                asyncio.get_running_loop().call_later(HANDOVER_DELAY, svc.stop_soon)
    except service_mod.ServiceError as exc:
        return web.json_response({"error": str(exc)}, status=409)
    return web.json_response({**status, "handover": handover, "stopping": not body["on"] and here})


async def linger(request: web.Request) -> web.Response:
    from homebase.server import require_setup_owner

    require_setup_owner(request)
    ok, command = await asyncio.to_thread(_svc(request).enable_linger)
    return web.json_response({"ok": ok, "command": command})


def routes(app: web.Application) -> None:
    app[EXIT_SOON] = _exit_soon
    app[SERVICE] = service_mod.for_config
    app.add_routes([web.get("/api/service", get_status), web.post("/api/service", change),
                    web.post("/api/service/linger", linger)])
