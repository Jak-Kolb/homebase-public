from dataclasses import replace
from pathlib import Path

from homebase.server import make_app
from homebase.tools import load_tools
from tests.conftest import signup

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "tools"


def test_sample_tool_loads():
    (tool,) = load_tools(EXAMPLES)
    assert tool.id == "gettysburg-quiz" and tool.kind == "static" and tool.chat.widget


async def test_sample_tool_serves_under_strict_csp(config, aiohttp_client):
    client = await aiohttp_client(make_app(replace(config, tools_extra_dirs=(EXAMPLES,))))
    assert (await signup(client, "owner", "1111")).status == 201
    page = await client.get("/t/gettysburg-quiz/")
    assert page.status == 200 and "quiz.js" in await page.text()
    assert "unsafe-inline" not in page.headers["Content-Security-Policy"].split("script-src")[1].split(";")[0]
