"""Example homebase plugin. Run the hub with this folder on the import path:

    PYTHONPATH=plugins HOMEBASE_PLUGINS=hello_plugin homebase

It shows each hook once: an MCP scope and tool, a web page with a header link, and a startup hook.
"""

from __future__ import annotations

from aiohttp import web

from homebase.mcp_tools import GENERAL, McpTool

HELLO_READ = "hello:read"


def _hello(ctx, args: dict) -> tuple[str, bool]:
    name = str(args.get("name") or "world")[:40]
    return f"Hello, {name}!", False


TOOLS = [
    McpTool(
        name="hello",
        title="Say hello",
        description="Returns a greeting. An example tool from the hello plugin.",
        input_schema={"type": "object", "properties": {"name": {"type": "string"}}, "additionalProperties": False},
        func=_hello,
        scope=HELLO_READ,
        kind=GENERAL,  # reaches nothing of the hub owner's, so every account's AI apps may have it
    )
]


async def hello_page(request: web.Request) -> web.Response:
    return web.Response(text="Hello from a plugin.", content_type="text/plain")


def register(reg) -> None:
    reg.add_scope(HELLO_READ, "use the example hello tool", "hello says hello; call it to check a plugin loaded.")
    reg.add_mcp_tools(TOOLS)
    reg.add_routes(lambda app: app.add_routes([web.get("/hello", hello_page)]))
    reg.add_nav("Hello", "/hello")
    reg.on_startup(lambda app: app.setdefault("hello_started", True))
