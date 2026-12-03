import sys
from dataclasses import replace
from pathlib import Path

from homebase import api_tokens, plugins
from homebase.mcp_tools import load_tools
from homebase.server import make_app
from tests.conftest import signup

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins"))


def test_example_plugin_registers_scope_tool_and_nav():
    prev = plugins.ACTIVE
    try:
        reg = plugins.load(("hello_plugin",), activate=True)
        assert "hello:read" in api_tokens.SCOPES
        assert load_tools(reg)["hello"].scope == "hello:read"
        assert [n.href for n in reg.nav] == ["/hello"]
        assert ("hello:read", "hello says hello; call it to check a plugin loaded.") in reg.instructions
        plugins.load((), activate=True)
        assert "hello:read" not in api_tokens.SCOPES
    finally:
        plugins.ACTIVE = prev


def test_no_plugins_means_core_tools_only():
    tools = load_tools(plugins.load(()))
    assert "hello" not in tools and "list_runs" not in tools
    assert {"list_subjects", "search_notes", "get_note", "post_to_board"} <= set(tools)


async def test_example_plugin_route_and_startup(config, aiohttp_client):
    app = make_app(replace(config, plugins=("hello_plugin",)))
    assert app["hello_started"] is True
    client = await aiohttp_client(app)
    assert await (await client.get("/hello")).text() == "Hello from a plugin."
    await signup(client, "jak", "1111")
    home = await (await client.get("/")).text()
    assert "href='/hello'" in home
