"""Install, upgrade and uninstall Ollama from the Ask panel (the hub's owner only)."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import aiohttp
from aiohttp import web

from homebase import ollama_install

INSTALLER = web.AppKey("ollama_installer", Callable)
LOCK = web.AppKey("ollama_install_lock", asyncio.Lock)


def _session() -> aiohttp.ClientSession:
    # Its own session: no overall timeout (the download is large), and it honors HTTPS_PROXY and
    # NO_PROXY the way curl does, for machines that reach the internet through a proxy.
    return aiohttp.ClientSession(trust_env=True)


async def _body(request: web.Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="request body must be JSON") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="expected a JSON object")
    return body


async def info(request: web.Request) -> web.Response:
    from homebase.server import require_setup_owner

    require_setup_owner(request)
    try:
        async with _session() as session:
            return web.json_response(await request.app[INSTALLER]().info(session))
    except ollama_install.InstallError as exc:
        return web.json_response({"error": str(exc)}, status=409)


async def install(request: web.Request) -> web.StreamResponse:
    """Streams one JSON object per line: download progress, verify, unpack, service, then done or error."""
    from homebase.server import require_setup_owner

    require_setup_owner(request)
    upgrade = (await _body(request)).get("upgrade") is True
    lock = request.app[LOCK]
    if lock.locked():
        return web.json_response({"error": "Ollama is already being installed."}, status=409)
    async with lock:
        resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson", "Cache-Control": "no-store"})
        await resp.prepare(request)

        async def send(event: dict) -> None:
            await resp.write((json.dumps(event) + "\n").encode())

        try:
            async with _session() as session:
                await request.app[INSTALLER]().install(session, send, upgrade=upgrade)
        except ollama_install.InstallError as exc:
            await send({"stage": "error", "error": str(exc)})
        except OSError as exc:
            await send({"stage": "error", "error": f"Installing failed: {exc.strerror or exc.__class__.__name__}"})
        await resp.write_eof()
        return resp


async def uninstall(request: web.Request) -> web.Response:
    from homebase.server import require_setup_owner

    require_setup_owner(request)
    delete_models = (await _body(request)).get("delete_models") is True
    if request.app[LOCK].locked():
        return web.json_response({"error": "Ollama is being installed; try again when it finishes."}, status=409)
    try:
        await asyncio.to_thread(request.app[INSTALLER]().uninstall, delete_models=delete_models)
    except ollama_install.InstallError as exc:
        return web.json_response({"error": str(exc)}, status=409)
    return web.json_response({"ok": True, "deleted_models": delete_models})


def routes(app: web.Application) -> None:
    app[INSTALLER] = ollama_install.Installer
    app[LOCK] = asyncio.Lock()
    app.add_routes([web.get("/api/ollama/install", info), web.post("/api/ollama/install", install),
                    web.post("/api/ollama/uninstall", uninstall)])
