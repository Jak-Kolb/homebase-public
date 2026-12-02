"""Agent API tokens, rate limits, private hosts, and what the logs keep."""

from __future__ import annotations

import json
import logging
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from homebase import admin_cli
from homebase.api_tokens import (
    TokenError,
    create_token,
    list_agents,
    load_agent,
    revoke_all_api,
    revoke_token,
    set_binding,
)
from homebase.config import Config
from homebase.db import Database
from homebase.mcp_server import make_mcp_app
from homebase.notes import NotesStore
from homebase.owner_plugin.oauth import revoke_all
from homebase.ratelimit import SlidingWindowLimiter

PUBLIC = "https://notes.example.test:10000"
HOST = {"Host": "notes.example.test:10000"}
TAILNET_HOST = "homebox.example.ts.net:8444"
TAILNET_IP = "100.64.0.30"
# How each door looks to the app: tailscale serve forwards a tailnet client; Funnel marks its requests.
TAILNET = {"Host": TAILNET_HOST, "X-Forwarded-For": TAILNET_IP}
FUNNEL = {**HOST, "Tailscale-Funnel-Request": "?1", "X-Forwarded-For": "203.0.113.50"}
LOOPBACK = {"Host": "127.0.0.1:8811"}
SECRET_QUERY = "zebracornflux"


def make_cfg(tmp_path: Path, **overrides) -> Config:
    cfg = Config(
        bind_host="127.0.0.1",
        bind_port=8080,
        allowed_hosts=frozenset({"127.0.0.1"}),
        data_dir=tmp_path / "data",
        tools_dir=tmp_path / "tools",
        repo_root=tmp_path,
        mcp_public_url=PUBLIC,
        mcp_owner_login="owner@example.com",
        mcp_extra_hosts=(TAILNET_HOST, "127.0.0.1:8811"),
        llm_model="osgilai",
    )
    return replace(cfg, **overrides)


@pytest.fixture
def env(tmp_path: Path):
    cfg = make_cfg(tmp_path)
    db = Database(cfg.db_path)
    store = NotesStore(cfg.notes_root, cfg.notes_cache_dir)
    store.save_text("BCI papers/review.md", f"# Review\n\n## Decoders\nNeurons in motor cortex encode velocity. {SECRET_QUERY}\n")
    yield cfg, db, store
    db.close()


async def client_for(aiohttp_client, cfg, db, store):
    return await aiohttp_client(make_mcp_app(cfg, db, store))


@pytest.fixture
async def mcp(env, aiohttp_client):
    return await client_for(aiohttp_client, *env)


async def rpc(mcp, token: str, method: str, params: dict | None = None, host: dict | None = None, extra: dict | None = None):
    """A JSON-RPC call; through the tailnet door unless host says otherwise."""
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    headers = {**(host or TAILNET), "Authorization": f"Bearer {token}", **(extra or {})}
    return await mcp.post("/mcp", json=body, headers=headers)


async def test_api_token_lists_and_searches(mcp, env):
    _, db, _ = env
    token = create_token(db, "claude-mac")  # a new token: notes:read, tailnet door
    tools = (await (await rpc(mcp, token, "tools/list")).json())["result"]["tools"]
    assert [t["name"] for t in tools] == ["list_subjects", "search_notes", "get_note"]
    resp = await rpc(mcp, token, "tools/call", {"name": "search_notes", "arguments": {"query": "neuron velocity"}})
    result = (await resp.json())["result"]
    assert not result["isError"] and "BCI papers/review.md > Decoders" in result["content"][0]["text"]
    agent = load_agent(db, "claude-mac")
    assert agent.scopes == {"notes:read"} and agent.doors == {"tailnet"} and not agent.honor
    assert agent.last_used_at and agent.last_ip == TAILNET_IP


async def test_tokens_are_hashed_and_names_checked(env):
    _, db, _ = env
    token = create_token(db, "grok-mac")
    with db.connect() as conn:
        dump = "\n".join(str(tuple(r)) for r in conn.execute("SELECT * FROM mcp_api_tokens"))
    assert token not in dump
    with pytest.raises(TokenError):
        create_token(db, "grok-mac")
    with pytest.raises(TokenError):
        create_token(db, "Bad Name!")
    rotated = create_token(db, "grok-mac", replace=True)
    assert rotated != token


async def test_revoke_and_unknown_tokens(mcp, env):
    _, db, _ = env
    token = create_token(db, "claude-homebox")
    assert (await rpc(mcp, token, "ping")).status == 200
    assert (await rpc(mcp, "shm_not-a-real-token", "ping")).status == 401
    assert (await rpc(mcp, "garbage", "ping")).status == 401
    revoke_all(db)  # OAuth-only revoke keeps agent tokens
    assert (await rpc(mcp, token, "ping")).status == 200
    assert revoke_token(db, "claude-homebox") is True
    assert (await rpc(mcp, token, "ping")).status == 401
    other = create_token(db, "grokbot")
    assert revoke_all_api(db) == 1
    assert (await rpc(mcp, other, "ping")).status == 401
    assert [a.name for a in list_agents(db)] == ["claude-ai"]  # the OAuth profile is not a token


async def test_per_token_rate_limit_returns_429(env, aiohttp_client):
    cfg, db, store = env
    mcp = await client_for(aiohttp_client, replace(cfg, mcp_rate_token_per_min=3), db, store)
    a, b = create_token(db, "a"), create_token(db, "b")
    for _ in range(3):
        assert (await rpc(mcp, a, "ping")).status == 200
    limited = await rpc(mcp, a, "ping")
    assert limited.status == 429 and int(limited.headers["Retry-After"]) >= 1
    assert (await rpc(mcp, b, "ping")).status == 200  # other tokens unaffected


async def test_per_ip_and_auth_endpoint_limits(env, aiohttp_client):
    cfg, db, store = env
    mcp = await client_for(aiohttp_client, replace(cfg, mcp_rate_ip_per_min=5, mcp_rate_auth_per_min=2), db, store)
    ip1 = {**HOST, "X-Forwarded-For": "203.0.113.7"}
    body = {"client_name": "x", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}
    assert (await mcp.post("/register", json=body, headers=ip1)).status == 201
    assert (await mcp.post("/register", json=body, headers=ip1)).status == 201
    assert (await mcp.post("/register", json=body, headers=ip1)).status == 429
    # a client-supplied X-Forwarded-For prefix does not pick the key: the last entry does
    spoof = {**HOST, "X-Forwarded-For": "198.51.100.1, 203.0.113.7"}
    assert (await mcp.get("/.well-known/oauth-authorization-server", headers=spoof)).status == 200
    assert (await mcp.get("/.well-known/oauth-authorization-server", headers=ip1)).status == 200
    assert (await mcp.get("/.well-known/oauth-authorization-server", headers=ip1)).status == 429
    ip2 = {**HOST, "X-Forwarded-For": "203.0.113.8"}
    assert (await mcp.get("/.well-known/oauth-authorization-server", headers=ip2)).status == 200


def test_sliding_window_frees_up():
    now = [0.0]
    limiter = SlidingWindowLimiter(2, window=60, clock=lambda: now[0])
    assert limiter.hit("k") is None and limiter.hit("k") is None
    assert limiter.hit("k") == pytest.approx(60)
    now[0] = 30.0
    assert limiter.hit("k") == pytest.approx(30)
    now[0] = 60.5
    assert limiter.hit("k") is None
    assert SlidingWindowLimiter(0).hit("k") is None  # 0 disables


async def test_main_log_has_no_arguments_and_responses_do_not_echo_query(mcp, env, caplog):
    _, db, _ = env
    token = create_token(db, "grok-homebox")
    caplog.set_level(logging.INFO)
    args = {"query": SECRET_QUERY}
    result = (await (await rpc(mcp, token, "tools/call", {"name": "search_notes", "arguments": args})).json())["result"]
    text = result["content"][0]["text"]
    assert text.startswith("1 matching passage:")  # the passage itself may contain the word
    missing = {"name": "search_notes", "arguments": {"query": "qqqnothingmatches"}}
    none = (await (await rpc(mcp, token, "tools/call", missing)).json())["result"]["content"][0]["text"]
    assert "qqqnothingmatches" not in none
    assert "search_notes" in caplog.text and "api:grok-homebox" in caplog.text
    assert SECRET_QUERY not in caplog.text and "qqqnothingmatches" not in caplog.text


async def test_audit_log_is_opt_in_private_and_rotates(env, aiohttp_client, tmp_path):
    cfg, db, store = env
    audit = tmp_path / "state" / "mcp_audit.jsonl"
    mcp = await client_for(aiohttp_client, replace(cfg, mcp_audit_log=audit, mcp_audit_max_bytes=600), db, store)
    token = create_token(db, "claude-mac")
    await rpc(mcp, token, "tools/call", {"name": "search_notes", "arguments": {"query": "neurons"}})
    entry = json.loads(audit.read_text().splitlines()[0])
    assert entry["tool"] == "search_notes" and entry["args"] == {"query": "neurons"}
    assert entry["caller"] == "api:claude-mac" and entry["results"] == 1 and entry["status"] == "ok"
    assert entry["door"] == "tailnet" and entry["ip"] == TAILNET_IP
    assert stat.S_IMODE(audit.stat().st_mode) == 0o600
    for _ in range(10):
        await rpc(mcp, token, "tools/call", {"name": "list_subjects"})
    assert audit.with_name("mcp_audit.jsonl.1").exists() and audit.stat().st_size <= 600
    # off by default
    off = await client_for(aiohttp_client, cfg, db, store)
    await rpc(off, token, "tools/call", {"name": "list_subjects"})


async def test_private_hosts_serve_mcp_only(mcp, env):
    _, db, _ = env
    token = create_token(db, "claude-homebox")
    set_binding(db, "claude-homebox", ["tailnet", "loopback"])
    assert (await rpc(mcp, token, "ping", host=TAILNET)).status == 200
    assert (await rpc(mcp, token, "ping", host=LOOPBACK)).status == 200
    assert (await rpc(mcp, "nope", "ping", host=TAILNET)).status == 401  # tokens still required
    assert (await mcp.get("/authorize", headers=TAILNET)).status == 404  # OAuth stays on the public host
    funnel = {"Tailscale-Funnel-Request": "?1"}
    assert (await rpc(mcp, token, "ping", host=TAILNET, extra=funnel)).status == 404
    assert (await rpc(mcp, token, "ping", host={"Host": "evil.example"})).status == 403


async def test_funnel_marked_request_never_approves(mcp):
    owner = {**HOST, "Tailscale-User-Login": "owner@example.com", "X-Forwarded-For": "100.64.0.30"}
    assert (await mcp.get("/authorize", headers={**owner, "Tailscale-Funnel-Request": "?1"})).status == 403


def test_admin_cli_writes_0600_file_and_never_prints_token(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOMEBASE_DATA_DIR", str(tmp_path / "data"))
    out = tmp_path / "secrets" / "homebase_mcp_claude-mac.token"
    with pytest.raises(SystemExit) as done:
        admin_cli.main(["mcp-token", "create", "claude-mac", "--out", str(out)])
    assert done.value.code == 0
    token = out.read_text().strip()
    assert token.startswith("hbm_") and stat.S_IMODE(out.stat().st_mode) == 0o600
    assert stat.S_IMODE(out.parent.stat().st_mode) == 0o700
    printed = capsys.readouterr()
    assert token not in printed.out + printed.err
    with pytest.raises(SystemExit) as again:
        admin_cli.main(["mcp-token", "create", "claude-mac", "--out", str(out)])
    assert again.value.code == 1 and out.read_text().strip() == token
    with pytest.raises(SystemExit) as rot:
        admin_cli.main(["mcp-token", "create", "claude-mac", "--out", str(out), "--rotate"])
    assert rot.value.code == 0 and out.read_text().strip() != token
    with pytest.raises(SystemExit):
        admin_cli.main(["mcp-token", "list"])
    listing = capsys.readouterr().out
    assert "claude-mac" in listing and out.read_text().strip() not in listing
    with pytest.raises(SystemExit) as rev:
        admin_cli.main(["mcp-token", "revoke", "claude-mac"])
    assert rev.value.code == 0
    db = Database(tmp_path / "data" / "hub.db")
    assert [a.name for a in list_agents(db)] == ["claude-ai"]
    db.close()


def test_config_reads_mcp_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOMEBASE_MCP_RATE_TOKEN_PER_MIN", "7")
    monkeypatch.setenv("HOMEBASE_MCP_RATE_IP_PER_MIN", "8")
    monkeypatch.setenv("HOMEBASE_MCP_RATE_AUTH_PER_MIN", "9")
    monkeypatch.setenv("HOMEBASE_MCP_EXTRA_HOSTS", "a.ts.net:8444, 127.0.0.1:8811")
    monkeypatch.setenv("HOMEBASE_MCP_AUDIT_LOG", str(tmp_path / "a.jsonl"))
    cfg = Config.from_env()
    assert (cfg.mcp_rate_token_per_min, cfg.mcp_rate_ip_per_min, cfg.mcp_rate_auth_per_min) == (7, 8, 9)
    assert cfg.mcp_extra_hosts == ("a.ts.net:8444", "127.0.0.1:8811")
    assert cfg.mcp_audit_log == (tmp_path / "a.jsonl").resolve()
    monkeypatch.delenv("HOMEBASE_MCP_AUDIT_LOG")
    assert Config.from_env().mcp_audit_log is None


async def test_alias_host_serves_mcp_to_funnel(aiohttp_client, env):
    cfg, db, store = env
    cfg = replace(cfg, mcp_alias_hosts=("old.example:10000",))
    client = await client_for(aiohttp_client, cfg, db, store)
    token = create_token(db, "grokbot")
    set_binding(db, "grokbot", ["funnel"])
    old = {"Host": "old.example:10000", "Tailscale-Funnel-Request": "?1", "X-Forwarded-For": "203.0.113.50"}
    assert (await rpc(client, token, "ping", host=old)).status == 200
    assert (await rpc(client, "nope", "ping", host=old)).status == 401
    assert (await client.get("/authorize", headers=old)).status == 404  # OAuth only on the public host
    assert (await client.get("/.well-known/oauth-authorization-server", headers=old)).status == 404
