"""Per-agent MCP access: scopes, bindings (door and client IP), honor, the old-database migration, and the CLI."""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import replace

import pytest
from tests.test_mcp_tokens import FUNNEL, HOST, LOOPBACK, TAILNET, TAILNET_HOST, TAILNET_IP, make_cfg, rpc

from study_hub import admin_cli
from study_hub.api_tokens import (
    SCOPES,
    TokenError,
    create_token,
    load_agent,
    revoke_token,
    set_binding,
    set_honor,
    set_scopes,
    token_hash,
)
from study_hub.db import Database
from study_hub.mcp_server import make_mcp_app
from study_hub.mcp_tools import load_tools
from study_hub.notes import NotesStore

TOOL_SCOPES = {
    "list_subjects": "notes:read", "search_notes": "notes:read", "get_note": "notes:read",
    "read_board": "board:read", "get_post": "board:read", "get_digest": "board:read", "post_to_board": "board:write",
    "mark_seen": "board:write", "mark_done": "board:write", "check_notifications": "board:read",
    "list_runs": "b2t:read", "get_run_summary": "b2t:read", "compare_runs": "b2t:read", "get_registry": "b2t:read",
    "train_status": "b2t:read", "list_jobs": "b2t:read", "get_job": "b2t:read", "job_log": "b2t:read",
    "gpu_status": "b2t:read", "homebox_status": "ops:read", "ask_local_llm": "llm:ask",
    "message_claudebot": "duet:chat", "check_claudebot_reply": "duet:chat", "read_claudebot_inbox": "duet:chat",
    "reply_to_duet": "duet:chat",
}
# Duet tools are also pinned to one agent each (test_duet.py), so an agent with `all` doesn't see them.
DUET_TOOLS = {n for n, s in TOOL_SCOPES.items() if s == "duet:chat"}


@pytest.fixture
def env(tmp_path):
    cfg = make_cfg(tmp_path, mcp_audit_log=tmp_path / "audit.jsonl")
    db = Database(cfg.db_path)
    store = NotesStore(cfg.notes_root, cfg.notes_cache_dir)
    store.save_text("BCI papers/review.md", "# Review\nNeurons encode velocity.\n")
    yield cfg, db, store
    db.close()


@pytest.fixture
async def mcp(env, aiohttp_client):
    return await aiohttp_client(make_mcp_app(*env))


def audit_entries(cfg) -> list[dict]:
    return [json.loads(line) for line in cfg.mcp_audit_log.read_text().splitlines()]


async def tool_names(mcp, token, host=None) -> list[str]:
    return [t["name"] for t in (await (await rpc(mcp, token, "tools/list", host=host)).json())["result"]["tools"]]


# ----------------------------------------------------------------- scopes


def test_every_tool_needs_exactly_one_known_scope():
    assert {name: tool.scope for name, tool in load_tools().items()} == TOOL_SCOPES
    assert set(TOOL_SCOPES.values()) == set(SCOPES)


async def test_tools_list_and_instructions_follow_scopes(mcp, env):
    _, db, _ = env
    token = create_token(db, "claude-mac", scopes=["all"])
    assert set(await tool_names(mcp, token)) == set(TOOL_SCOPES) - DUET_TOOLS
    init = (await (await rpc(mcp, token, "initialize")).json())["result"]["instructions"]
    for name in ("search_notes", "list_runs", "homebox_status", "read_board", "post_to_board", "ask_local_llm"):
        assert name in init
    set_scopes(db, "claude-mac", ["notes:read", "board:write", "llm:ask"], granted=False)
    assert set(await tool_names(mcp, token)) == {n for n, s in TOOL_SCOPES.items() if s in ("board:read", "b2t:read", "ops:read")}
    init = (await (await rpc(mcp, token, "initialize")).json())["result"]["instructions"]
    assert "read_board" in init and "list_runs" in init and "homebox_status" in init
    for name in ("search_notes", "post_to_board", "ask_local_llm"):
        assert name not in init
    set_scopes(db, "claude-mac", ["all"], granted=False)
    assert await tool_names(mcp, token) == []
    init = (await (await rpc(mcp, token, "initialize")).json())["result"]["instructions"]
    assert init == "claude-mac has no tool scopes yet. Jak grants them with: study-hub-admin mcp-token grant claude-mac SCOPE"


async def test_calling_a_tool_without_its_scope_names_the_scope_and_grant_command(mcp, env):
    _, db, _ = env
    token = create_token(db, "grok-mac")  # notes:read only
    result = (await (await rpc(mcp, token, "tools/call", {"name": "homebox_status"})).json())["result"]
    assert result["isError"]
    assert result["content"][0]["text"] == (
        "homebox_status needs the ops:read scope, which grok-mac does not have. "
        "Jak can grant it with: study-hub-admin mcp-token grant grok-mac ops:read"
    )
    unknown = await (await rpc(mcp, token, "tools/call", {"name": "rm_rf"})).json()
    assert unknown["error"]["message"] == "Unknown tool: rm_rf"


# ----------------------------------------------------------------- doors and bindings


@pytest.mark.parametrize("headers, door, ip", [
    (TAILNET, "tailnet", TAILNET_IP),
    ({"Host": TAILNET_HOST, "X-Forwarded-For": "fd7a:115c:a1e0::1"}, "tailnet", "fd7a:115c:a1e0::1"),
    (FUNNEL, "funnel", "203.0.113.50"),
    (LOOPBACK, "loopback", "127.0.0.1"),
    ({**HOST, "X-Forwarded-For": "203.0.113.9"}, "unknown", "203.0.113.9"),  # forwarded, but not by Funnel
    ({"Host": "127.0.0.1:8811", "X-Forwarded-For": "127.0.0.1"}, "unknown", "127.0.0.1"),  # not a direct connection
])
async def test_door_and_client_ip_are_classified_and_audited(mcp, env, headers, door, ip):
    cfg, db, _ = env
    token = create_token(db, "dev-coach")
    set_binding(db, "dev-coach", ["tailnet", "loopback", "funnel"])
    set_honor(db, "dev-coach", True)  # so the unknown door is allowed (and logged) too
    result = (await (await rpc(mcp, token, "tools/call", {"name": "list_subjects"}, host=headers)).json())["result"]
    assert not result["isError"]
    call = [e for e in audit_entries(cfg) if e.get("tool") == "list_subjects"][-1]
    assert (call["door"], call["ip"]) == (door, ip)
    assert load_agent(db, "dev-coach").last_ip == ip


async def test_binding_refuses_other_doors_and_ips(mcp, env, caplog):
    cfg, db, _ = env
    caplog.set_level(logging.INFO)
    token = create_token(db, "claude-homebox")
    set_binding(db, "claude-homebox", ["tailnet", "loopback"], [TAILNET_IP])
    assert (await rpc(mcp, token, "ping")).status == 200
    assert (await rpc(mcp, token, "ping", host=LOOPBACK)).status == 200  # loopback needs no IP
    other_ip = await rpc(mcp, token, "ping", host={**TAILNET, "X-Forwarded-For": "100.64.0.20"})
    body = await other_ip.json()
    assert other_ip.status == 403 and body["error"] == "outside_binding"
    assert "it came from 100.64.0.20; claude-homebox may connect from: 100.64.0.30" in body["error_description"]
    assert "study-hub-admin mcp-token bind claude-homebox" in body["error_description"]
    funnel = await rpc(mcp, token, "tools/list", host=FUNNEL)
    assert funnel.status == 403
    assert "it came through the funnel door; claude-homebox may use: tailnet loopback" in (await funnel.json())["error_description"]
    assert (await mcp.get("/mcp", headers={**FUNNEL, "Authorization": f"Bearer {token}"})).status == 403
    refusals = [e for e in audit_entries(cfg) if e.get("event") == "outside_binding"]
    assert [(e["door"], e["ip"], e["outcome"]) for e in refusals] == [
        ("tailnet", "100.64.0.20", "refused"), ("funnel", "203.0.113.50", "refused"), ("funnel", "203.0.113.50", "refused"),
    ]
    assert "outside its binding" in caplog.text and "refused" in caplog.text
    assert load_agent(db, "claude-homebox").last_ip == "127.0.0.1"  # refused requests are not uses


async def test_honor_allows_and_logs_uses_outside_the_binding(mcp, env, caplog):
    cfg, db, _ = env
    caplog.set_level(logging.INFO)
    token = create_token(db, "grokbot", scopes=["notes:read"])
    set_binding(db, "grokbot", ["funnel"])
    set_honor(db, "grokbot", True)
    assert (await rpc(mcp, token, "ping", host=FUNNEL)).status == 200  # inside the binding: nothing logged
    result = (await (await rpc(mcp, token, "tools/call", {"name": "list_subjects"}, host=TAILNET)).json())["result"]
    assert not result["isError"]
    [event] = [e for e in audit_entries(cfg) if e.get("event") == "outside_binding"]
    assert (event["caller"], event["door"], event["ip"], event["outcome"]) == (
        "api:grokbot", "tailnet", TAILNET_IP, "allowed (honor)")
    assert "api:grokbot (tailnet door, 100.64.0.30) outside its binding" in caplog.text
    assert "allowed (honor)" in caplog.text
    set_honor(db, "grokbot", False)
    assert (await rpc(mcp, token, "ping", host=TAILNET)).status == 403


async def test_write_rate_limit_still_applies_per_token(env, aiohttp_client):
    cfg, db, store = env
    mcp = await aiohttp_client(make_mcp_app(replace(cfg, board_rate_posts_per_min=1), db, store))
    token = create_token(db, "grokbot", scopes=["board:write"])
    set_binding(db, "grokbot", ["funnel"])
    args = {"name": "post_to_board", "arguments": {"channel": "ops", "title": "t", "body": "b"}}
    assert not (await (await rpc(mcp, token, "tools/call", args, host=FUNNEL)).json())["result"]["isError"]
    limited = (await (await rpc(mcp, token, "tools/call", args, host=FUNNEL)).json())["result"]
    assert limited["isError"] and "Too many writes" in limited["content"][0]["text"]


# ----------------------------------------------------------------- migration


def test_old_database_migrates_in_place_and_old_tokens_keep_working(tmp_path):
    path = tmp_path / "hub.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE mcp_api_tokens (name TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, scope TEXT NOT NULL,"
                 " created_at TEXT NOT NULL, last_used_at TEXT)")
    conn.execute("INSERT INTO mcp_api_tokens VALUES ('claude-homebox', ?, 'notes:read board:write', 'c1', 'u1')",
                 (token_hash("shm_old-writer"),))
    conn.execute("INSERT INTO mcp_api_tokens VALUES ('grokbot', ?, 'notes:read', 'c2', NULL)", (token_hash("shm_old-reader"),))
    conn.commit()
    conn.close()
    db = Database(path)
    writer, reader, oauth = load_agent(db, "claude-homebox"), load_agent(db, "grokbot"), load_agent(db, "claude-ai")
    assert writer.scopes == set(SCOPES) - {"duet:chat"} and writer.doors == {"tailnet", "loopback", "funnel"} and not writer.honor
    assert (writer.created_at, writer.last_used_at) == ("c1", "u1")
    assert reader.scopes == set(SCOPES) - {"board:write", "duet:chat"}
    assert oauth.scopes == {"notes:read", "board:read", "b2t:read", "ops:read"} and oauth.doors == {"funnel"} and oauth.honor
    with db.connect() as c:
        assert c.execute("SELECT name FROM mcp_api_tokens WHERE token_hash = ?", (token_hash("shm_old-writer"),)).fetchone()
    set_scopes(db, "grokbot", ["llm:ask"], granted=False)
    db.close()
    db = Database(path)  # opening again changes nothing
    assert "llm:ask" not in load_agent(db, "grokbot").scopes
    db.close()


async def test_migrated_token_value_still_authenticates(tmp_path, aiohttp_client):
    cfg = make_cfg(tmp_path)
    cfg.db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(cfg.db_path)
    conn.execute("CREATE TABLE mcp_api_tokens (name TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, scope TEXT NOT NULL,"
                 " created_at TEXT NOT NULL, last_used_at TEXT)")
    conn.execute("INSERT INTO mcp_api_tokens VALUES ('claude-mac', ?, 'notes:read', 'c', NULL)", (token_hash("shm_kept"),))
    conn.commit()
    conn.close()
    db = Database(cfg.db_path)
    mcp = await aiohttp_client(make_mcp_app(cfg, db, NotesStore(cfg.notes_root, cfg.notes_cache_dir)))
    assert (await rpc(mcp, "shm_kept", "ping")).status == 200
    assert "homebox_status" in await tool_names(mcp, "shm_kept")
    db.close()


# ----------------------------------------------------------------- profiles and CLI


def test_profile_rules(tmp_path):
    db = Database(tmp_path / "hub.db")
    create_token(db, "claude-homebox")
    with pytest.raises(TokenError, match="too close"):
        create_token(db, "claude_ai")  # imitates the OAuth profile
    with pytest.raises(TokenError, match="no token"):
        create_token(db, "claude-ai")
    with pytest.raises(TokenError, match="mcp-revoke"):
        revoke_token(db, "claude-ai")
    with pytest.raises(TokenError, match="not an IP"):
        set_binding(db, "claude-homebox", ["tailnet"], ["homebox"])
    with pytest.raises(TokenError, match="doors"):
        set_binding(db, "claude-homebox", ["internet"])
    agent = set_binding(db, "claude-homebox", ["loopback", "tailnet"], ["100.64.0.10", "100.64.0.10"])
    assert agent.doors == {"tailnet", "loopback"} and agent.ips == ("100.64.0.10",)
    assert set_binding(db, "claude-homebox", ["tailnet"]).ips == ()  # a new binding replaces the old one
    db.close()


def run_cli(*argv) -> int:
    with pytest.raises(SystemExit) as done:
        admin_cli.main(["mcp-token", *argv])
    return done.value.code


def test_admin_cli_manages_profiles(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STUDY_HUB_DATA_DIR", str(tmp_path / "data"))
    out = tmp_path / "s" / "claude-mac.token"
    assert run_cli("create", "claude-mac", "--out", str(out)) == 0
    assert run_cli("grant", "claude-mac", "all") == 0
    assert run_cli("bind", "claude-mac", "tailnet", "--ip", "100.64.0.20") == 0
    assert run_cli("ungrant", "claude-ai", "b2t:read", "ops:read") == 0
    assert run_cli("honor", "claude-ai", "off") == 0
    assert run_cli("bind", "claude-ai", "funnel", "tailnet") == 0
    capsys.readouterr()
    assert run_cli("list") == 0
    listing = capsys.readouterr().out.splitlines()
    assert listing[0].split() == ["name", "kind", "scopes", "doors", "IPs", "honor", "last", "used", "last", "IP"]
    assert listing[1].split() == ["claude-ai", "oauth", "notes:read", "board:read", "tailnet", "funnel", "any", "off", "never", "-"]
    assert listing[2].split() == ["claude-mac", "token", "all", "tailnet", "100.64.0.20", "off", "never", "-"]
    assert out.read_text().strip() not in "\n".join(listing)
    assert run_cli("create", "claude-ai", "--out", str(tmp_path / "s" / "x.token")) == 1
    assert run_cli("revoke", "claude-ai") == 1
    assert run_cli("bind", "nobody", "tailnet") == 1
    assert "No agent named 'nobody'" in capsys.readouterr().err
    db = Database(tmp_path / "data" / "hub.db")
    assert load_agent(db, "claude-mac").scopes == set(SCOPES)
    db.close()


def test_admin_cli_help_explains_honor(capsys):
    assert run_cli("--help") == 0
    text = capsys.readouterr().out
    assert "honor" in text and "not enforced" in text and "logged" in text and "claude-ai" in text
