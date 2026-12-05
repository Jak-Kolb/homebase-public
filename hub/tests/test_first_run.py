from dataclasses import replace

import pytest

from homebase.config import Config
from homebase.server import make_app
from tests.conftest import login, origin_for, signup


@pytest.fixture
def quiz_config(config, monkeypatch, tmp_path):
    monkeypatch.setenv("HOMEBASE_DATA_DIR", str(config.data_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("HOMEBASE_TOOLS_EXTRA_DIR", raising=False)
    return replace(config, tools_extra_dirs=Config.from_env().tools_extra_dirs)


async def test_existing_tools_have_help_in_settings_without_a_first_run_card(quiz_config, aiohttp_client):
    client = await aiohttp_client(make_app(quiz_config))
    assert (await signup(client, "owner", "1111")).status == 201
    home = await (await client.get("/")).text()
    assert 'id="settingsMenu"' in home and "href='/help'>Help / Tutorials" in home
    for guidance in ("firstRun", "addExampleQuiz", "addSamples", "tool.toml"):
        assert guidance not in home
    help_page = await (await client.get("/help")).text()
    for guidance in ("Help / Tutorials", "tool.toml", "Connect a sandboxed bot", "addExampleQuiz", "addSamples",
                     "Setup prompt for cloud agents"):
        assert guidance in help_page
    assert "/help/agent-instructions" in help_page
    assert 'id="copyCloudPrompt"' in help_page
    assert "/help/agent-instructions" not in home
    download = await client.get("/help/agent-instructions")
    text = await download.text()
    assert download.status == 200 and "attachment" in download.headers["Content-Disposition"]
    assert "{owner}" in text and "{bot}" in text and "Optional development workflow" in text

    added = await (await client.post("/api/notes/samples", json={}, headers={"Origin": origin_for(client)})).json()
    assert sorted(added["added"]) == ["Sample/about-homebase.md", "Sample/gettysburg-address.md"]
    again = await (await client.post("/api/notes/samples", json={}, headers={"Origin": origin_for(client)})).json()
    assert again["added"] == []
    assert "addSamples" not in await (await client.get("/help")).text()


async def test_help_and_first_run_are_admin_only(quiz_config, aiohttp_client, tmp_path):
    client = await aiohttp_client(make_app(replace(quiz_config, tools_dir=tmp_path / "empty")))
    assert (await client.get("/help")).status == 401
    assert (await signup(client, "owner", "1111")).status == 201
    assert (await signup(client, "guest", "2222")).status == 201
    home = await (await client.get("/")).text()
    assert "firstRun" not in home and "/help" not in home
    assert (await client.get("/help")).status == 403
    assert (await client.get("/help/agent-instructions")).status == 403
    assert (await client.post("/api/notes/samples", json={}, headers={"Origin": origin_for(client)})).status == 403
    assert (await client.post("/api/tools/example-quiz/dismiss", headers={"Origin": origin_for(client)})).status == 403


async def test_help_is_in_settings_across_hub_and_tool_pages(quiz_config, aiohttp_client):
    client = await aiohttp_client(make_app(quiz_config))
    assert (await signup(client, "owner", "1111")).status == 201
    shared = ("/", "/board", "/notes", "/t/demo/", "/t/future_app/")
    admin_only = ("/bots", "/approvals", "/access", "/help")
    link = "href='/help'>Help / Tutorials"
    for path in (*shared, *admin_only):
        resp = await client.get(path)
        assert resp.status == 200, path
        html = await resp.text()
        assert html.count(link) == 1, path
        assert ('id="settingsMenu" hidden' in html or '<details class="homebase-tool-settings">' in html), path

    assert (await signup(client, "guest", "2222", access=("materials", "board", "tools", "ask"))).status == 201
    for path in shared:
        resp = await client.get(path)
        assert resp.status == 200 and link not in await resp.text(), path
    for path in admin_only:
        resp = await client.get(path)
        assert resp.status == 403 and link not in await resp.text(), path


async def test_tool_settings_preserve_custom_adapter_fragments(config, aiohttp_client):
    tool = config.tools_dir / "settings_fixture"
    tool.mkdir()
    (tool / "tool.toml").write_text('name = "Settings fixture"\nkind = "app"\n')
    (tool / "adapter.py").write_text(
        "from aiohttp import web\n"
        "def mount(app, prefix, ctx_factory):\n"
        "    async def page(request):\n"
        "        ctx_factory(request)\n"
        "        return web.Response(text='<!doctype html><body>Adapter page</body>', content_type='text/html',\n"
        "                            headers={'ETag': '\"before\"'})\n"
        "    async def fragment(request):\n"
        "        ctx_factory(request)\n"
        "        return web.Response(text='<p>Fragment</p>', content_type='text/html')\n"
        "    app.router.add_get(prefix + '/', page)\n"
        "    app.router.add_get(prefix + '/fragment', fragment)\n"
    )
    client = await aiohttp_client(make_app(config))
    assert (await signup(client, "owner", "1111")).status == 201
    path = "/t/settings_fixture/"
    admin_page = await client.get(path)
    assert "Help / Tutorials</a></details></body>" in await admin_page.text()
    assert admin_page.headers["Cache-Control"] == "no-store" and "ETag" not in admin_page.headers
    assert await (await client.get(path + "fragment")).text() == "<p>Fragment</p>"
    assert (await signup(client, "guest", "2222")).status == 201
    assert await (await client.get(path)).text() == "<!doctype html><body>Adapter page</body>"


async def test_dismissal_is_saved_for_a_new_session_and_hub_restart(quiz_config, aiohttp_client, tmp_path):
    cfg = replace(quiz_config, tools_dir=tmp_path / "empty")
    client = await aiohttp_client(make_app(cfg))
    assert (await signup(client, "owner", "1111")).status == 201
    dismiss = "/api/tools/example-quiz/dismiss"
    assert (await client.post(dismiss)).status == 403
    assert "dismissFirstRun" in await (await client.get("/")).text()
    for _ in range(2):
        assert (await client.post(dismiss, headers={"Origin": origin_for(client)})).status == 200
    assert "addExampleQuiz" not in await (await client.get("/")).text()

    new_client = await aiohttp_client(make_app(cfg))
    assert (await login(new_client, "owner", "1111")).status == 200
    assert "addExampleQuiz" not in await (await new_client.get("/")).text()
    assert "addExampleQuiz" in await (await new_client.get("/help")).text()


async def test_existing_materials_hide_the_quiz_prompt(quiz_config, aiohttp_client, tmp_path):
    client = await aiohttp_client(make_app(replace(quiz_config, tools_dir=tmp_path / "empty")))
    assert (await signup(client, "owner", "1111")).status == 201
    assert (await client.post("/api/notes/samples", headers={"Origin": origin_for(client)})).status == 200
    assert "addExampleQuiz" not in await (await client.get("/")).text()


@pytest.mark.parametrize("extra_dir", ["tool_content", "custom-tools"])
async def test_admin_can_install_and_open_example_quiz(quiz_config, aiohttp_client, extra_dir, tmp_path):
    quiz_config = replace(quiz_config, tools_dir=tmp_path / "empty")
    tool_dir = quiz_config.data_dir / extra_dir
    if extra_dir != "tool_content":
        quiz_config = replace(quiz_config, tools_extra_dirs=(tool_dir,))
    client = await aiohttp_client(make_app(quiz_config))
    assert (await signup(client, "owner", "1111")).status == 201
    home = await (await client.get("/")).text()
    assert "id='addExampleQuiz'" in home
    assert "/t/gettysburg-quiz/" not in home

    headers = {"Origin": origin_for(client)}
    resp = await client.post("/api/tools/example-quiz", json={}, headers=headers)
    assert resp.status == 200 and (await resp.json())["added"] is True
    installed = tool_dir / "gettysburg-quiz"
    source = quiz_config.repo_root.parent / "examples" / "tools" / "gettysburg-quiz"
    assert {
        path.relative_to(installed): path.read_bytes()
        for path in installed.rglob("*") if path.is_file()
    } == {
        path.relative_to(source): path.read_bytes()
        for path in source.rglob("*") if path.is_file()
    }
    home = await (await client.get("/")).text()
    assert "id='addExampleQuiz'" not in home and "/t/gettysburg-quiz/" in home
    assert "Open the example quiz" in await (await client.get("/help")).text()
    quiz = await client.get("/t/gettysburg-quiz/")
    assert quiz.status == 200 and "quiz.js" in await quiz.text()

    (installed / "README.md").write_text("Keep my changes.")
    again = await client.post("/api/tools/example-quiz", json={}, headers=headers)
    assert again.status == 200 and (await again.json())["added"] is False
    assert (installed / "README.md").read_text() == "Keep my changes."

    installed.rename(tmp_path / "removed-quiz")
    restarted = await aiohttp_client(make_app(quiz_config))
    assert (await login(restarted, "owner", "1111")).status == 200
    assert "addExampleQuiz" not in await (await restarted.get("/")).text()


async def test_example_quiz_install_requires_admin_and_same_origin(quiz_config, aiohttp_client):
    client = await aiohttp_client(make_app(quiz_config))
    assert (await signup(client, "owner", "1111")).status == 201
    for headers in ({}, {"Origin": "https://other.example"}):
        denied = await client.post("/api/tools/example-quiz", json={}, headers=headers)
        assert denied.status == 403 and await denied.text() == "cross-origin request refused"

    assert (await signup(client, "guest", "2222")).status == 201
    assert "addExampleQuiz" not in await (await client.get("/")).text()
    denied = await client.post("/api/tools/example-quiz", json={}, headers={"Origin": origin_for(client)})
    assert denied.status == 403 and (await denied.json())["error"] == "admin only"
    assert not (quiz_config.data_dir / "tool_content").exists()


async def test_example_quiz_preserves_a_disabled_tool_with_the_same_id(quiz_config, aiohttp_client, tmp_path):
    extra = tmp_path / "extra"
    previous = tmp_path / "legacy" / "another-folder"
    previous.mkdir(parents=True)
    manifest = previous / "tool.toml"
    contents = 'id = "gettysburg-quiz"\nname = "Custom quiz"\nkind = "static"\nroot = "www"\nenabled = false\n'
    manifest.write_text(contents)
    cfg = replace(quiz_config, tools_dir=tmp_path / "empty", tools_extra_dirs=(extra, previous.parent))
    client = await aiohttp_client(make_app(cfg))
    assert (await signup(client, "owner", "1111")).status == 201
    assert "addExampleQuiz" not in await (await client.get("/")).text()

    resp = await client.post("/api/tools/example-quiz", json={}, headers={"Origin": origin_for(client)})
    assert resp.status == 409
    assert not extra.exists()
    assert manifest.read_text() == contents
