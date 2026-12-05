from dataclasses import replace

import pytest

from homebase.config import Config
from homebase.server import make_app
from tests.conftest import origin_for, signup


@pytest.fixture
def quiz_config(config, monkeypatch, tmp_path):
    monkeypatch.setenv("HOMEBASE_DATA_DIR", str(config.data_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("HOMEBASE_TOOLS_EXTRA_DIR", raising=False)
    return replace(config, tools_extra_dirs=Config.from_env().tools_extra_dirs)


async def test_admin_sees_first_run_card_and_can_add_samples(config, aiohttp_client):
    cfg = replace(config, repo_root=config.repo_root)  # hub/, so examples/ is the clone's
    client = await aiohttp_client(make_app(cfg))
    assert (await signup(client, "owner", "1111")).status == 201
    home = await (await client.get("/")).text()
    assert "id='firstRun'" in home and "firstrun.js" in home and "addSamples" in home
    added = await (await client.post("/api/notes/samples", json={}, headers={"Origin": origin_for(client)})).json()
    assert sorted(added["added"]) == ["Sample/about-homebase.md", "Sample/gettysburg-address.md"]
    again = await (await client.post("/api/notes/samples", json={}, headers={"Origin": origin_for(client)})).json()
    assert again["added"] == []
    assert "addSamples" not in await (await client.get("/")).text()  # the library has files now


async def test_first_run_card_is_admin_only(client):
    assert (await signup(client, "owner", "1111")).status == 201
    assert (await signup(client, "guest", "2222")).status == 201
    assert "firstRun" not in await (await client.get("/")).text()
    assert (await client.post("/api/notes/samples", json={}, headers={"Origin": origin_for(client)})).status == 403


@pytest.mark.parametrize("extra_dir", ["tool_content", "custom-tools"])
async def test_admin_can_install_and_open_example_quiz(quiz_config, aiohttp_client, extra_dir):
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
    quiz = await client.get("/t/gettysburg-quiz/")
    assert quiz.status == 200 and "quiz.js" in await quiz.text()

    (installed / "README.md").write_text("Keep my changes.")
    again = await client.post("/api/tools/example-quiz", json={}, headers=headers)
    assert again.status == 200 and (await again.json())["added"] is False
    assert (installed / "README.md").read_text() == "Keep my changes."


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
    cfg = replace(quiz_config, tools_extra_dirs=(extra, previous.parent))
    client = await aiohttp_client(make_app(cfg))
    assert (await signup(client, "owner", "1111")).status == 201

    resp = await client.post("/api/tools/example-quiz", json={}, headers={"Origin": origin_for(client)})
    assert resp.status == 409
    assert not extra.exists()
    assert manifest.read_text() == contents
