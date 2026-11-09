"""Mount the ml_practice studio as a per-user study-hub app tool."""

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import quote

from aiohttp import web

MLP_ROOT = Path("/home/user/code/ml_practice")
MLP_SRC = MLP_ROOT / "src"


def _ensure_mlp_path() -> None:
    src = str(MLP_SRC)
    if src not in sys.path:
        sys.path.insert(0, src)


def mount(app: web.Application, prefix: str, ctx_factory) -> None:
    """Register studio routes under ``prefix`` (e.g. ``/t/ml_practice``)."""
    _ensure_mlp_path()
    from practice.catalog import reset_drill_home, set_drill_home
    from practice.runtime import reset_command_wrapper, set_command_wrapper
    from studio.sandbox import available as sandbox_available
    from studio.sandbox import command_wrapper
    from studio.server import configure_studio

    sandbox_ok = sandbox_available()

    @web.middleware
    async def per_user(request: web.Request, handler):
        try:
            ctx = ctx_factory(request)
        except web.HTTPUnauthorized:
            if request.method in ("GET", "HEAD") and request.headers.get("Upgrade", "").lower() != "websocket":
                target = str(request.rel_url.path_qs)
                raise web.HTTPFound("/login?next=" + quote(target, safe="")) from None
            raise
        home_token = set_drill_home(ctx.data_dir)
        wrap_token = set_command_wrapper(command_wrapper) if sandbox_ok else None
        request["hub_ctx"] = ctx
        try:
            return await handler(request)
        finally:
            if wrap_token is not None:
                reset_command_wrapper(wrap_token)
            reset_drill_home(home_token)

    sub = web.Application(middlewares=[per_user])
    configure_studio(
        sub,
        public_prefix=prefix,
        hub_mode=True,
        route_prefix="",
        sample_data=False,
    )
    app.add_subapp(prefix, sub)


async def chat_context(ctx, body: dict) -> str:
    """Page material for the hub chat: prompt, editor buffer, last result, hint marking."""
    _ensure_mlp_path()
    from drill import cli
    from practice.catalog import reset_drill_home, set_drill_home
    from studio.page_context import page_material, workspace_bits

    page = body.get("page") if isinstance(body.get("page"), dict) else {}
    merged = {
        **page,
        "code": page.get("code", body.get("code")),
        "file": page.get("file", body.get("file")),
        "result": page.get("result", body.get("result")),
    }
    token = set_drill_home(ctx.data_dir)
    try:
        material, attempt = page_material(page)
        if attempt is not None:
            cli.mark_chat(attempt)
        extras = workspace_bits(merged)
        return "\n\n".join(part for part in (material, extras) if part)
    finally:
        reset_drill_home(token)
