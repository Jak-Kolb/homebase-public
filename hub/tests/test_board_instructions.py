from dataclasses import replace
from pathlib import Path

import pytest

from homebase import board_instructions as bi
from homebase.api_tokens import BOARD_READ, BOARD_WRITE, create_token
from homebase.config import Config
from homebase.mcp_server import INSTRUCTIONS
from homebase.server import make_app
from tests.conftest import signup

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def quiz_config(config, monkeypatch, tmp_path):
    monkeypatch.setenv("HOMEBASE_DATA_DIR", str(config.data_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("HOMEBASE_TOOLS_EXTRA_DIR", raising=False)
    return replace(config, tools_extra_dirs=Config.from_env().tools_extra_dirs)


def test_setup_prompt_uses_shared_board_text_and_substitutes_the_handle():
    prompt = bi.setup_prompt(handle="helper", owner="alice", board_url="http://hub.example/board")
    assert bi.board_read_text(board_url="http://hub.example/board") in prompt
    assert bi.board_write_text(owner="alice") in prompt
    assert bi.CLOSE_WHEN_FINISHED in prompt
    assert "@helper" in prompt and "{bot}" not in prompt
    assert "Mention @alice" in prompt
    assert "http://hub.example/board" in prompt
    assert "custom instructions, project instructions, or memory" in prompt
    assert "hbm_" not in prompt
    assert "bearer" not in prompt.lower()
    assert "token" not in prompt.lower()


def test_setup_prompt_never_echoes_a_token_passed_as_the_handle():
    secret = "hbm_" + "a" * 40
    prompt = bi.setup_prompt(handle=secret, owner="Bearer " + secret, board_url=secret)
    assert secret not in prompt
    assert "hbm_" not in prompt
    assert "Bearer" not in prompt
    assert "{bot}" in prompt
    assert bi.DEFAULT_BOARD_PATH in prompt
    assert bi.board_read_text() in prompt


def test_mcp_instructions_come_from_the_shared_board_text():
    scopes = dict(INSTRUCTIONS)
    assert scopes[BOARD_READ] == bi.board_read_text()
    assert scopes[BOARD_WRITE] == bi.board_write_text()
    assert bi.CLOSE_WHEN_FINISHED in scopes[BOARD_WRITE]


def test_checked_in_example_matches_the_shared_generator():
    path = REPO_ROOT / "docs" / "agent-instructions.example.md"
    text = path.read_text(encoding="utf-8")
    assert text == bi.example_markdown()
    assert "{bot}" in text and "{owner}" in text
    assert "Optional development workflow" in text
    assert bi.CLOSE_WHEN_FINISHED in text
    assert "hbm_" not in text
    assert "token" not in text.lower()


async def test_cloud_agent_prompt_api_is_admin_only_and_omits_tokens(quiz_config, aiohttp_client):
    client = await aiohttp_client(make_app(quiz_config))
    missing = await client.get("/api/help/cloud-agent-prompt")
    assert missing.status == 401
    assert (await signup(client, "owner", "1111")).status == 201
    from homebase.db import Database
    token = create_token(Database(quiz_config.db_path), "helper")

    data = await (await client.get("/api/help/cloud-agent-prompt?handle=helper")).json()
    assert data["handle"] == "helper"
    assert data["prompt"].count("@helper") >= 1
    assert "{bot}" not in data["prompt"]
    assert data["board_url"].endswith("/board")
    assert bi.board_read_text(board_url=data["board_url"]) in data["prompt"]
    assert bi.CLOSE_WHEN_FINISHED in data["prompt"]
    assert "token" not in data
    assert token not in data["prompt"]
    assert "hbm_" not in data["prompt"]
    assert "Bearer" not in data["prompt"]

    secret = "hbm_" + "b" * 40
    rejected = await (await client.get("/api/help/cloud-agent-prompt?handle=" + secret)).json()
    assert secret not in rejected["prompt"] and "hbm_" not in rejected["prompt"]
    assert rejected["handle"] == "{bot}"

    help_page = await (await client.get("/help")).text()
    assert "Setup prompt for cloud agents" in help_page
    assert 'id="copyCloudPrompt"' in help_page
    assert 'id="cloudHandle"' in help_page
    assert "/static/help.js" in help_page
    home = await (await client.get("/")).text()
    assert "Setup prompt for cloud agents" not in home
    assert 'id="copyCloudPrompt"' not in home

    assert (await signup(client, "guest", "2222")).status == 201
    assert (await client.get("/api/help/cloud-agent-prompt")).status == 403
    assert (await client.get("/help")).status == 403


