"""Jak's approvals inbox: download sites for agents, connector sign-ins, the admin page and CLI."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from tests.conftest import origin_for, signup
from tests.test_mcp import CALLBACK, OWNER, auth_params, hidden_fields, register

from homebase import admin_cli, approvals
from homebase.approvals import ApprovalError, ApprovalStore, check_host
from homebase.db import Database
from homebase.oauth import APPROVALS
from homebase.owner_plugin.approvals_web import APPROVALS as WEB_APPROVALS
from tests.test_mcp import env, mcp  # noqa: F401  (the OAuth app fixtures)


@pytest.fixture
def store(tmp_path: Path):
    db = Database(tmp_path / "hub.db")
    yield ApprovalStore(db)
    db.close()


def shift_clock(monkeypatch, delta: timedelta) -> None:
    real = approvals.now
    monkeypatch.setattr(approvals, "now", lambda: real() + delta)


def test_site_requests_rules_and_expiry(store, monkeypatch):
    decision, first = store.egress_check("claude-homebox", "pypi.example.org")
    assert decision == "pending"
    assert store.egress_check("claude-homebox", "PYPI.example.org.") == ("pending", first)  # same request, bumped
    assert store.get(first).asks == 2
    assert store.egress_check("grok-homebox", "pypi.example.org")[0] == "pending"  # each agent asks for itself
    approved = store.decide(first, "approve", duration="hour")
    assert approved.status == "approved" and approved.note == "for an hour, claude-homebox only"
    assert store.egress_check("claude-homebox", "pypi.example.org") == ("allow", None)
    assert store.egress_check("grok-homebox", "pypi.example.org")[0] == "pending"
    with pytest.raises(ApprovalError, match="already approved"):
        store.decide(first, "deny")
    shift_clock(monkeypatch, timedelta(hours=2))
    assert store.egress_check("claude-homebox", "pypi.example.org") == ("pending", first)  # expired: ask again
    assert store.get(first).status == "pending"


def test_everyone_always_and_revoking(store):
    _, req = store.egress_check("claude-homebox", "files.example.org")
    store.decide(req, "approve", duration="always", everyone=True)
    for agent in ("claude-homebox", "grok-homebox", "codex-homebox"):
        assert store.egress_check(agent, "files.example.org") == ("allow", None)
    assert store.rules() == [{"host": "files.example.org", "agent": "*", "until": None, "approval_id": req,
                              "created_at": store.rules()[0]["created_at"]}]
    assert store.revoke_rule("files.example.org", "*")
    assert store.egress_check("grok-homebox", "files.example.org")[0] == "pending"


def test_denial_holds_for_a_day(store, monkeypatch):
    _, req = store.egress_check("claude-homebox", "paste.example.org")
    store.decide(req, "deny")
    assert store.egress_check("claude-homebox", "paste.example.org") == ("denied", req)
    assert store.get(req).asks == 1  # retries while denied don't refill the inbox
    shift_clock(monkeypatch, timedelta(days=1, minutes=1))
    assert store.egress_check("claude-homebox", "paste.example.org") == ("pending", req)


@pytest.mark.parametrize("bad", ["127.0.0.1", "10.0.0.1", "localhost", "", "a..b", "-x.org", "x" * 300 + ".org"])
def test_only_host_names_can_be_approved(bad):
    with pytest.raises(ApprovalError):
        check_host(bad)


def test_bad_decisions(store):
    _, req = store.egress_check("claude-homebox", "a.example.org")
    with pytest.raises(ApprovalError):
        store.decide(req, "maybe")
    with pytest.raises(ApprovalError):
        store.decide(req, "approve", duration="week")
    with pytest.raises(ApprovalError):
        store.decide(999, "approve")


# ----------------------------------------------------------------- OAuth through the inbox


async def connect_page(mcp, verifier="v" * 50):
    client_id = await register(mcp)
    page = await mcp.get("/authorize", params=auth_params(client_id, verifier), headers=OWNER)
    html = await page.text()
    return {**hidden_fields(html), "decision": "approve"}, int(re.search(r"request #(\d+)", html).group(1))


async def test_connector_needs_jaks_approval_and_it_works_once(mcp):
    fields, req = await connect_page(mcp)
    store = mcp.app[APPROVALS]
    assert store.get(req).kind == "oauth" and store.get(req).requester == "claude.ai"
    store.decide(req, "approve")
    first = await mcp.post("/authorize", data=fields, headers=OWNER, allow_redirects=False)
    assert first.status == 303 and "code=" in first.headers["Location"]
    assert store.get(req).status == "used"
    again = await mcp.post("/authorize", data=fields, headers=OWNER, allow_redirects=False)
    assert again.status == 400 and "Already used" in await again.text()


async def test_denied_connector_goes_back_with_access_denied(mcp):
    fields, req = await connect_page(mcp)
    mcp.app[APPROVALS].decide(req, "deny")
    resp = await mcp.post("/authorize", data=fields, headers=OWNER, allow_redirects=False)
    assert resp.status == 303
    query = parse_qs(urlparse(resp.headers["Location"]).query)
    assert resp.headers["Location"].startswith(CALLBACK) and query["error"] == ["access_denied"]


async def test_forged_owner_headers_alone_get_no_code(mcp):
    """A local process can send the tailnet identity headers itself; that only files a request."""
    fields, req = await connect_page(mcp)
    for _ in range(3):
        resp = await mcp.post("/authorize", data=fields, headers=OWNER, allow_redirects=False)
        assert resp.status == 200 and "Not approved yet" in await resp.text()
    assert mcp.app[APPROVALS].get(req).status == "pending"


# ----------------------------------------------------------------- admin page and CLI


async def test_admin_page_and_api(client, app):
    store = app[WEB_APPROVALS]
    _, req = store.egress_check("claude-homebox", "docs.example.org")
    assert (await client.get("/api/approvals")).status == 401
    assert (await signup(client, "jak", "1234")).status == 201  # the first account is the admin
    origin = {"Origin": origin_for(client)}
    page = await client.get("/approvals")
    assert page.status == 200 and "approvals.js" in await page.text()
    assert "href='/approvals'" in await (await client.get("/")).text()
    listing = await (await client.get("/api/approvals")).json()
    assert listing["approvals"][0]["subject"] == "docs.example.org" and listing["rules"] == []
    assert (await client.post(f"/api/approvals/{req}", json={"decision": "approve"})).status == 403  # no Origin
    resp = await client.post(f"/api/approvals/{req}", json={"decision": "approve", "duration": "always"}, headers=origin)
    assert resp.status == 200 and (await resp.json())["approval"]["note"] == "always, claude-homebox only"
    assert (await client.post(f"/api/approvals/{req}", json={"decision": "deny"}, headers=origin)).status == 400
    rules = (await (await client.get("/api/approvals")).json())["rules"]
    assert [r["host"] for r in rules] == ["docs.example.org"]
    gone = await client.delete("/api/approvals/rules", params={"host": "docs.example.org", "agent": "claude-homebox"},
                               headers=origin)
    assert gone.status == 200


async def test_non_admin_cannot_decide(client, app):
    assert (await signup(client, "jak", "1234")).status == 201
    await client.post("/api/logout", headers={"Origin": origin_for(client)})
    assert (await signup(client, "guest", "5678")).status == 201
    assert (await client.get("/api/approvals")).status == 403
    assert (await client.get("/approvals")).status == 403


def test_admin_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOMEBASE_DATA_DIR", str(tmp_path / "data"))
    db = Database(tmp_path / "data" / "hub.db")
    _, req = ApprovalStore(db).egress_check("grok-homebox", "wheels.example.org")
    db.close()

    def run(*argv) -> int:
        with pytest.raises(SystemExit) as done:
            admin_cli.main(list(argv))
        return done.value.code

    assert run("approvals", "list", "--pending") == 0
    assert f"#{req}  egress  wheels.example.org  asked by grok-homebox" in capsys.readouterr().out
    assert run("approvals", "approve", str(req), "--for", "always", "--everyone") == 0
    assert "approved: always, every agent" in capsys.readouterr().out
    assert run("approvals", "rules") == 0
    assert "wheels.example.org  every agent  until always" in capsys.readouterr().out
    assert run("approvals", "deny", str(req)) == 1  # already decided
    assert run("approvals", "unrule", "wheels.example.org", "*") == 0
    assert run("approvals", "unrule", "wheels.example.org", "*") == 1


def test_checking_without_filing(store):
    """The proxy checks every unlisted site it lets agents read; only a hit size limit files a request."""
    assert store.egress_check("claude-homebox", "docs.example.org", file=False) == ("limited", None)
    assert store.list() == []
    decision, req = store.egress_check("claude-homebox", "docs.example.org")
    assert decision == "pending"
    store.decide(req, "approve", duration="always")
    assert store.egress_check("claude-homebox", "docs.example.org", file=False) == ("allow", None)


def test_editing_rules_and_lifting_blocks(store):
    _, req = store.egress_check("grok-homebox", "data.example.org")
    store.decide(req, "approve", duration="hour")
    widened = store.set_rule("data.example.org", "grok-homebox", "always", everyone=True)
    assert widened == {"host": "data.example.org", "agent": "*", "until": None}
    narrowed = store.set_rule("data.example.org", "*", "day", everyone=False)
    assert narrowed["agent"] == "grok-homebox" and narrowed["until"]  # back to the agent that asked
    assert [r["agent"] for r in store.rules()] == ["grok-homebox"]
    with pytest.raises(ApprovalError):
        store.set_rule("data.example.org", "claude-homebox", "day", everyone=False)
    _, bad = store.egress_check("claude-homebox", "paste.example.org")
    store.decide(bad, "deny")
    assert [b.subject for b in store.blocks()] == ["paste.example.org"]
    assert store.lift_block(bad) and store.blocks() == []
    assert store.egress_check("claude-homebox", "paste.example.org", file=False) == ("limited", None)


async def test_existing_approvals_api(client, app):
    store = app[WEB_APPROVALS]
    _, req = store.egress_check("claude-homebox", "a.example.org")
    store.decide(req, "approve", duration="day")
    _, bad = store.egress_check("claude-homebox", "b.example.org")
    store.decide(bad, "deny")
    _, waiting = store.egress_check("claude-homebox", "c.example.org")
    assert (await signup(client, "jak", "1234")).status == 201
    origin = {"Origin": origin_for(client)}
    pending = await (await client.get("/api/approvals", params={"status": "pending"})).json()
    assert [a["id"] for a in pending["approvals"]] == [waiting]  # decided ones stay off the main list
    assert [b["subject"] for b in pending["blocks"]] == ["b.example.org"]
    edit = await client.patch("/api/approvals/rules", headers=origin,
                              json={"host": "a.example.org", "agent": "claude-homebox", "duration": "always", "everyone": True})
    assert edit.status == 200 and (await edit.json())["rule"]["agent"] == "*"
    assert (await client.delete(f"/api/approvals/blocks/{bad}", headers=origin)).status == 200
    assert (await client.delete(f"/api/approvals/blocks/{bad}", headers=origin)).status == 404
