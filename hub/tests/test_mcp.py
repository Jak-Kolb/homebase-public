from __future__ import annotations

import re
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from homebase.api_tokens import set_honor, set_scopes
from homebase.config import Config
from homebase.db import Database
from homebase.mcp_server import make_mcp_app
from homebase.notes import NotesStore
from homebase.owner_plugin.oauth import APPROVALS, pkce_s256, revoke_all

PUBLIC = "https://notes.example.test:10000"
HOST = {"Host": "notes.example.test:10000"}
FUNNEL = {**HOST, "Tailscale-Funnel-Request": "?1", "X-Forwarded-For": "203.0.113.50"}  # claude.ai's calls
OWNER = {**HOST, "Tailscale-User-Login": "Owner@Example.com", "X-Forwarded-For": "100.64.0.30"}
CALLBACK = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture
def env(tmp_path: Path):
    cfg = Config(
        bind_host="127.0.0.1",
        bind_port=8080,
        allowed_hosts=frozenset({"127.0.0.1"}),
        data_dir=tmp_path / "data",
        tools_dir=tmp_path / "tools",
        repo_root=tmp_path,
        mcp_public_url=PUBLIC,
        mcp_owner_login="owner@example.com",
    )
    db = Database(cfg.db_path)
    store = NotesStore(cfg.notes_root, cfg.notes_cache_dir)
    store.save_text("SCI 101/lecture-03.md", "# Lecture 3\n\n## Formants\nF1 tracks tongue height.\n")
    store.save_text("CHEM 201/week-1.md", "# Week 1\nKalman filters decode cursor velocity.\n")
    yield cfg, db, store
    db.close()


@pytest.fixture
async def mcp(env, aiohttp_client):
    cfg, db, store = env
    return await aiohttp_client(make_mcp_app(cfg, db, store))


async def register(mcp) -> str:
    resp = await mcp.post("/register", json={"client_name": "Claude", "redirect_uris": [CALLBACK]}, headers=HOST)
    assert resp.status == 201
    return (await resp.json())["client_id"]


def auth_params(client_id: str, verifier: str, state: str = "st4te") -> dict:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CALLBACK,
        "code_challenge": pkce_s256(verifier),
        "code_challenge_method": "S256",
        "state": state,
        "scope": "notes:read",
        "resource": f"{PUBLIC}/mcp",
    }


def hidden_fields(html: str) -> dict:
    return dict(re.findall(r"<input type='hidden' name='([^']+)' value='([^']*)'>", html))


async def approve(mcp, client_id: str, verifier: str) -> str:
    page = await mcp.get("/authorize", params=auth_params(client_id, verifier), headers=OWNER)
    assert page.status == 200
    html = await page.text()
    fields = {**hidden_fields(html), "decision": "approve"}
    # Continue before Jak approves the request in his inbox issues nothing.
    resp = await mcp.post("/authorize", data=fields, headers=OWNER, allow_redirects=False)
    assert resp.status == 200 and "Not approved yet" in await resp.text()
    mcp.app[APPROVALS].decide(int(re.search(r"request #(\d+)", html).group(1)), "approve")
    resp = await mcp.post("/authorize", data=fields, headers=OWNER, allow_redirects=False)
    assert resp.status == 303
    location = resp.headers["Location"]
    assert location.startswith(CALLBACK + "?")
    query = parse_qs(urlparse(location).query)
    assert query["state"] == ["st4te"]
    return query["code"][0]


async def get_tokens(mcp) -> tuple[str, dict]:
    client_id = await register(mcp)
    verifier = secrets.token_urlsafe(48)
    code = await approve(mcp, client_id, verifier)
    resp = await mcp.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_verifier": verifier,
            "resource": f"{PUBLIC}/mcp",
        },
        headers=HOST,
    )
    assert resp.status == 200, await resp.text()
    return client_id, await resp.json()


async def rpc(mcp, token: str, method: str, params: dict | None = None, msg_id: int = 1, host: dict = FUNNEL):
    body = {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}}
    headers = {**host, "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    return await mcp.post("/mcp", json=body, headers=headers)


async def test_unknown_host_refused(mcp):
    assert (await mcp.get("/.well-known/oauth-authorization-server")).status == 403
    forged = {"Tailscale-User-Login": "owner@example.com", "X-Forwarded-For": "100.64.0.30"}
    assert (await mcp.get("/authorize", headers=forged)).status == 403


async def test_mcp_needs_token_and_points_at_metadata(mcp):
    resp = await mcp.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers=HOST)
    assert resp.status == 401
    challenge = resp.headers["WWW-Authenticate"]
    assert f'resource_metadata="{PUBLIC}/.well-known/oauth-protected-resource/mcp"' in challenge
    bad = await mcp.post("/mcp", json={}, headers={**HOST, "Authorization": "Bearer nope"})
    assert bad.status == 401 and 'error="invalid_token"' in bad.headers["WWW-Authenticate"]
    assert (await mcp.get("/mcp", headers=HOST)).status == 401


async def test_metadata(mcp):
    prm = await (await mcp.get("/.well-known/oauth-protected-resource/mcp", headers=HOST)).json()
    assert prm["resource"] == f"{PUBLIC}/mcp" and prm["authorization_servers"] == [PUBLIC]
    asm = await (await mcp.get("/.well-known/oauth-authorization-server", headers=HOST)).json()
    assert asm["issuer"] == PUBLIC
    assert asm["registration_endpoint"] == f"{PUBLIC}/register"
    assert asm["code_challenge_methods_supported"] == ["S256"]
    assert "none" in asm["token_endpoint_auth_methods_supported"]


async def test_register_only_accepts_claude_callback(mcp):
    resp = await mcp.post("/register", json={"redirect_uris": ["https://evil.example/cb"]}, headers=HOST)
    assert resp.status == 400 and (await resp.json())["error"] == "invalid_redirect_uri"
    assert (await mcp.post("/register", data="nope", headers=HOST)).status == 400


@pytest.mark.parametrize(
    "headers",
    [
        HOST,  # public Funnel traffic: no identity headers
        {**OWNER, "X-Forwarded-For": "203.0.113.9"},  # identity header but a public source address
        {**OWNER, "Tailscale-User-Login": "someone@else.com"},  # another tailnet user
    ],
)
async def test_only_the_tailnet_owner_can_approve(mcp, headers):
    client_id = await register(mcp)
    params = auth_params(client_id, "v" * 50)
    assert (await mcp.get("/authorize", params=params, headers=headers)).status == 403
    resp = await mcp.post("/authorize", data={**params, "decision": "approve"}, headers=headers, allow_redirects=False)
    assert resp.status == 403


async def test_authorize_rejects_unknown_client_and_redirect(mcp):
    params = auth_params("nope", "v" * 50)
    assert (await mcp.get("/authorize", params=params, headers=OWNER)).status == 400
    client_id = await register(mcp)
    params = {**auth_params(client_id, "v" * 50), "redirect_uri": "https://evil.example/cb"}
    assert (await mcp.get("/authorize", params=params, headers=OWNER)).status == 400


async def test_authorize_requires_pkce(mcp):
    client_id = await register(mcp)
    params = {**auth_params(client_id, "v" * 50), "code_challenge_method": "plain"}
    resp = await mcp.get("/authorize", params=params, headers=OWNER, allow_redirects=False)
    assert resp.status == 303 and "error=invalid_request" in resp.headers["Location"]


async def test_tampered_consent_and_deny(mcp):
    client_id = await register(mcp)
    page = await mcp.get("/authorize", params=auth_params(client_id, "v" * 50), headers=OWNER)
    fields = hidden_fields(await page.text())
    tampered = {**fields, "code_challenge": pkce_s256("attacker"), "decision": "approve"}
    assert (await mcp.post("/authorize", data=tampered, headers=OWNER)).status == 400
    resp = await mcp.post("/authorize", data={**fields, "decision": "deny"}, headers=OWNER, allow_redirects=False)
    assert resp.status == 303 and "error=access_denied" in resp.headers["Location"]


async def test_code_exchange_checks_pkce_and_is_single_use(mcp):
    client_id = await register(mcp)
    verifier = secrets.token_urlsafe(48)
    code = await approve(mcp, client_id, verifier)
    base = {"grant_type": "authorization_code", "code": code, "client_id": client_id, "redirect_uri": CALLBACK}
    wrong = await mcp.post("/token", data={**base, "code_verifier": "wrong"}, headers=HOST)
    assert wrong.status == 400 and (await wrong.json())["error"] == "invalid_grant"
    # A failed attempt burns the code too.
    again = await mcp.post("/token", data={**base, "code_verifier": verifier}, headers=HOST)
    assert again.status == 400


async def test_full_flow_tools_and_refresh_rotation(mcp, env):
    _, db, _ = env
    client_id, tokens = await get_tokens(mcp)
    assert tokens["token_type"] == "Bearer" and tokens["refresh_token"]
    access = tokens["access_token"]

    init = await (await rpc(mcp, access, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})).json()
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert init["result"]["capabilities"] == {"tools": {"listChanged": False}}

    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    resp = await mcp.post("/mcp", json=note, headers={**HOST, "Authorization": f"Bearer {access}"})
    assert resp.status == 202

    tools = (await (await rpc(mcp, access, "tools/list")).json())["result"]["tools"]
    assert [t["name"] for t in tools][:3] == ["list_subjects", "search_notes", "get_note"]
    assert all(t["annotations"]["readOnlyHint"] for t in tools)

    listing = (await (await rpc(mcp, access, "tools/call", {"name": "list_subjects"})).json())["result"]
    assert "SCI 101/lecture-03.md" in listing["content"][0]["text"] and not listing["isError"]

    args = {"query": "tongue height", "subject": "sci 101"}
    found = (await (await rpc(mcp, access, "tools/call", {"name": "search_notes", "arguments": args})).json())
    text = found["result"]["content"][0]["text"]
    assert "SCI 101/lecture-03.md > Formants" in text and "F1 tracks tongue height" in text

    missing = {"name": "search_notes", "arguments": {"query": "x", "subject": "Nope"}}
    assert (await (await rpc(mcp, access, "tools/call", missing)).json())["result"]["isError"]

    got = await (await rpc(mcp, access, "tools/call", {"name": "get_note", "arguments": {"path": "CHEM 201/week-1.md"}})).json()
    assert "Kalman filters" in got["result"]["content"][0]["text"]
    bad = {"name": "get_note", "arguments": {"path": "../../etc/passwd"}}
    assert (await (await rpc(mcp, access, "tools/call", bad)).json())["result"]["isError"]

    unknown = await (await rpc(mcp, access, "tools/call", {"name": "rm_rf"})).json()
    assert unknown["error"]["code"] == -32602
    assert (await (await rpc(mcp, access, "resources/list")).json())["error"]["code"] == -32601
    assert (await mcp.get("/mcp", headers={**HOST, "Authorization": f"Bearer {access}"})).status == 405

    refresh = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id}
    resp = await mcp.post("/token", data=refresh, headers=HOST)
    assert resp.status == 200
    rotated = await resp.json()
    assert rotated["refresh_token"] != tokens["refresh_token"]
    reuse = await mcp.post("/token", data=refresh, headers=HOST)
    assert reuse.status == 400 and (await reuse.json())["error"] == "invalid_grant"
    assert (await rpc(mcp, rotated["access_token"], "ping")).status == 200

    revoke_all(db)
    assert (await rpc(mcp, rotated["access_token"], "ping")).status == 401


async def test_approval_page_describes_the_claude_ai_profile(mcp, env):
    _, db, _ = env
    client_id = await register(mcp)
    page = await (await mcp.get("/authorize", params=auth_params(client_id, "v" * 50), headers=OWNER)).text()
    assert "<strong>claude-ai</strong> profile" in page
    assert "<li>list, search and read the notes library</li>" in page and "post to the agent" not in page
    assert "the public internet (the Tailscale Funnel URL)" in page and "Honor is on" in page
    set_scopes(db, "claude-ai", ["board:write"], granted=True)
    set_honor(db, "claude-ai", False)
    page = await (await mcp.get("/authorize", params=auth_params(client_id, "v" * 50), headers=OWNER)).text()
    assert "<li>post to the agent message board</li>" in page and "anywhere else are refused" in page
    set_scopes(db, "claude-ai", ["all"], granted=False)
    page = await (await mcp.get("/authorize", params=auth_params(client_id, "v" * 50), headers=OWNER)).text()
    assert "It can't use any tools yet" in page


async def test_oauth_callers_use_the_claude_ai_profile(mcp, env):
    _, db, _ = env
    _, tokens = await get_tokens(mcp)
    access = tokens["access_token"]
    names = [t["name"] for t in (await (await rpc(mcp, access, "tools/list")).json())["result"]["tools"]]
    assert "list_runs" in names and "read_board" in names
    assert "post_to_board" not in names and "ask_local_llm" not in names  # the default profile only reads
    set_scopes(db, "claude-ai", ["b2t:read", "ops:read", "board:read"], granted=False)
    names = [t["name"] for t in (await (await rpc(mcp, access, "tools/list")).json())["result"]["tools"]]
    assert names == ["list_subjects", "search_notes", "get_note"]
    init = (await (await rpc(mcp, access, "initialize")).json())["result"]["instructions"]
    assert "search_notes" in init and "read_board" not in init and "list_runs" not in init
    # Honor off and bound to Funnel: the same token from the tailnet is refused.
    set_honor(db, "claude-ai", False)
    tailnet = {**HOST, "X-Forwarded-For": "100.64.0.30"}
    refused = await rpc(mcp, access, "ping", host=tailnet)
    assert refused.status == 403 and (await refused.json())["error"] == "outside_binding"
    assert (await rpc(mcp, access, "ping")).status == 200


async def test_origin_header_must_match(mcp):
    _, tokens = await get_tokens(mcp)
    headers = {**HOST, "Authorization": f"Bearer {tokens['access_token']}", "Origin": "https://evil.example"}
    resp = await mcp.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=headers)
    assert resp.status == 403


async def test_search_finds_pptx_and_docx(mcp, env):
    from docx import Document
    from pptx import Presentation

    _cfg, _db, store = env
    doc = Document()
    doc.add_heading("Auditory nerve", level=1)
    doc.add_paragraph("Myelination of the auditory nerve improves synchrony.")
    dpath = store.root.parent / "nerve.docx"
    doc.save(dpath)
    store.save_upload("CHEM 201", "nerve.docx", dpath.read_bytes())

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[0])
    if slide.shapes.title is not None:
        slide.shapes.title.text = "Place theory of hearing"
    ppath = store.root.parent / "place.pptx"
    prs.save(ppath)
    store.save_upload("CHEM 201", "place.pptx", ppath.read_bytes())

    _client_id, tokens = await get_tokens(mcp)
    access = tokens["access_token"]
    found = await (
        await rpc(mcp, access, "tools/call", {"name": "search_notes", "arguments": {"query": "myelination synchrony"}})
    ).json()
    body = found["result"]["content"][0]["text"]
    assert "nerve.docx" in body and "Myelination" in body

    found = await (
        await rpc(mcp, access, "tools/call", {"name": "search_notes", "arguments": {"query": "place theory"}})
    ).json()
    body = found["result"]["content"][0]["text"]
    assert "place.pptx" in body

    got = await (
        await rpc(
            mcp,
            access,
            "tools/call",
            {"name": "get_note", "arguments": {"path": "CHEM 201/place.pptx", "start": 1, "end": 1}},
        )
    ).json()
    body = got["result"]["content"][0]["text"]
    assert "Original file: CHEM 201/place.pptx" in body
    assert "Type: pptx" in body
