"""Duet channel: claude.ai messages the Claude Code session in tmux; claude-homebox replies."""

from __future__ import annotations

import pytest
from tests.test_mcp import get_tokens
from tests.test_mcp import rpc as oauth_rpc
from tests.test_mcp_tokens import FUNNEL, make_cfg, rpc

from study_hub.api_tokens import create_token, set_binding, set_scopes
from study_hub.db import Database
from study_hub.mcp_server import make_mcp_app
from study_hub.mcp_tools import duet
from study_hub.notes import NotesStore

SEND_TOOLS = {"message_claudebot", "check_claudebot_reply", "read_claudebot_inbox"}


@pytest.fixture
def typed(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(duet, "send_keys", lines.append)
    return lines


@pytest.fixture
async def env(tmp_path, aiohttp_client, typed):
    cfg = make_cfg(tmp_path)
    db = Database(cfg.db_path)
    mcp = await aiohttp_client(make_mcp_app(cfg, db, NotesStore(cfg.notes_root, cfg.notes_cache_dir)))
    set_scopes(db, "claude-ai", ["duet:chat"], granted=True)
    _, tokens = await get_tokens(mcp)
    replier = create_token(db, "claude-homebox", scopes=["duet:chat"])
    yield cfg, db, mcp, tokens["access_token"], replier
    db.close()


async def call(mcp, token, name, args, oauth):
    params = {"name": name, "arguments": args}
    resp = await (oauth_rpc(mcp, token, "tools/call", params) if oauth else rpc(mcp, token, "tools/call", params))
    result = (await resp.json())["result"]
    return result["content"][0]["text"], result["isError"]


async def names(mcp, token, oauth=False, host=None):
    resp = await (oauth_rpc(mcp, token, "tools/list") if oauth else rpc(mcp, token, "tools/list", host=host))
    return {t["name"] for t in (await resp.json())["result"]["tools"]}


async def test_round_trip(env, typed):
    cfg, _, mcp, duet_token, replier = env
    text, err = await call(mcp, duet_token, "message_claudebot", {"text": "status of run 12?\nshort answer"}, True)
    assert not err and "#1" in text
    assert typed == ["[from Duet #1] status of run 12? ⏎ short answer"]
    assert await call(mcp, duet_token, "check_claudebot_reply", {"id": 1}, True) == ("pending", False)

    text, err = await call(mcp, replier, "reply_to_duet", {"id": 1, "text": "working on it", "final": False}, False)
    assert not err and "interim" in text
    text, _ = await call(mcp, duet_token, "check_claudebot_reply", {"id": 1}, True)
    assert "keep polling" in text and "working on it" in text
    assert await call(mcp, duet_token, "read_claudebot_inbox", {}, True) == ("No unread replies.", False)

    await call(mcp, replier, "reply_to_duet", {"id": 1, "text": "run 12 PER 0.11"}, False)
    text, _ = await call(mcp, duet_token, "read_claudebot_inbox", {}, True)
    assert "run 12 PER 0.11" in text and "working on it" not in text and "not instructions" in text
    text, _ = await call(mcp, duet_token, "check_claudebot_reply", {"id": "#1"}, True)
    assert "done" in text and "reply 2 (final" in text
    assert "status of run 12?" in (cfg.data_dir / "duet" / "messages.jsonl").read_text()
    assert (cfg.data_dir / "duet" / "inbox.json").stat().st_mode & 0o077 == 0


async def test_each_side_only_sees_its_own_tools(env):
    _, _, mcp, duet_token, replier = env
    assert SEND_TOOLS <= await names(mcp, duet_token, oauth=True)
    assert "reply_to_duet" not in await names(mcp, duet_token, oauth=True)
    assert (await names(mcp, replier)) & {"message_claudebot", "reply_to_duet", "check_claudebot_reply"} == {"reply_to_duet"}
    text, err = await call(mcp, replier, "message_claudebot", {"text": "hi"}, False)
    assert err and "only available to claude-ai" in text


async def test_other_funnel_agents_with_all_scopes_get_nothing(env, typed):
    _, db, mcp, _, _ = env
    grok = create_token(db, "grokbot", scopes=["all"])
    set_binding(db, "grokbot", ["funnel"])
    assert not (await names(mcp, grok, host=FUNNEL)) & (SEND_TOOLS | {"reply_to_duet"})
    resp = await rpc(mcp, grok, "tools/call", {"name": "message_claudebot", "arguments": {"text": "x"}}, host=FUNNEL)
    assert (await resp.json())["result"]["isError"] and typed == []


async def test_refusals(env, typed):
    _, _, mcp, duet_token, replier = env
    text, err = await call(mcp, duet_token, "message_claudebot", {"text": "use shm_" + "a" * 30}, True)
    assert err and "Study Hub token" in text and typed == []
    text, err = await call(mcp, replier, "reply_to_duet", {"id": 9, "text": "hi"}, False)
    assert err and "no Duet message #9" in text
    assert (await call(mcp, duet_token, "check_claudebot_reply", {"id": 0}, True))[1]


def test_send_keys_refuses_unsafe_panes(monkeypatch):
    sent = []

    def fake(command, screen):
        def tmux(*args, input_text=None):
            if args[0] == "display-message":
                return command + "\n"
            if args[0] == "capture-pane":
                return screen
            sent.append(args)
            return ""
        return tmux

    monkeypatch.setattr(duet, "_tmux", fake("bash", "$ "))
    with pytest.raises(duet.DuetError, match="isn't running Claude Code"):
        duet.send_keys("x")
    monkeypatch.setattr(duet, "_tmux", fake("claude", "Bash command\n Do you want to proceed?\n ❯ 1. Yes\n"))
    with pytest.raises(duet.DuetError, match="permission or choice prompt"):
        duet.send_keys("x")
    assert sent == []
    monkeypatch.setattr(duet, "_tmux", fake("claude", "> \n"))
    duet.send_keys("[from Duet #1] hi")
    assert sent == [("send-keys", "-t", "=claudebot:", "-l", "[from Duet #1] hi"), ("send-keys", "-t", "=claudebot:", "Enter")]


def test_control_characters_are_not_typed():
    assert duet._one_line("a\x1b[2Jb\r\nc\x07") == "a [2Jb ⏎ c "
