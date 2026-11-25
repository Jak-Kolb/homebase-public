"""The /approvals page's relay to approverd: list, approve with a code, deny, switches."""

from __future__ import annotations

import json
import socket
import threading
from dataclasses import replace

import pytest
from tests.conftest import origin_for, signup

from study_hub.server import make_app

PENDING = {"id": 7, "kind": "root", "agent": "claude-homebox", "status": "pending", "review": "Run as root: id",
           "flags": ["root command"], "reason": "", "fingerprint": "f" * 64, "created_at": 0, "expires_at": 0,
           "result": None, "note": None}


class FakeApproverd:
    """A stand-in for approverd on a Unix socket: records requests, answers like the real one."""

    def __init__(self, path):
        self.path, self.requests = str(path), []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        self.sock.listen()
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                req = json.loads(conn.makefile().readline())
                self.requests.append(req)
                conn.sendall((json.dumps(self.answer(req)) + "\n").encode())

    def answer(self, req):
        if req["op"] == "list":
            return {"ok": True, "proposals": [PENDING]}
        if req["op"] == "switches":
            return {"ok": True, "switches": [], "enrolled": True}
        if req["op"] == "approve":
            if req["code"] != "123456":
                return {"ok": False, "error": "That code is not valid (or was already used)."}
            return {"ok": True, "proposal": {**PENDING, "status": "done", "result": {"exit": 0, "output": "uid=0"}}}
        if req["op"] == "deny":
            return {"ok": True, "proposal": {**PENDING, "status": "denied"}}
        if req["op"] == "switch":
            return {"ok": True, "scope": req["scope"], "enabled": req["on"], "cancelled": 1}
        return {"ok": False, "error": "unknown"}


@pytest.fixture
async def admin(config, tmp_path, aiohttp_client):
    fake = FakeApproverd(tmp_path / "approverd.sock")
    client = await aiohttp_client(make_app(replace(config, approverd_socket=tmp_path / "approverd.sock")))
    assert (await signup(client, "jak", "1234")).status == 201
    yield client, fake, {"Origin": origin_for(client)}
    fake.sock.close()


async def test_list_approve_deny_and_switch(admin):
    client, fake, origin = admin
    listing = await (await client.get("/api/proposals")).json()
    assert listing["available"] and listing["proposals"][0]["id"] == 7 and listing["enrolled"]
    bad = await client.post("/api/proposals/7", json={"decision": "approve", "fingerprint": "f" * 64, "code": "000000"},
                            headers=origin)
    assert bad.status == 400 and "not valid" in (await bad.json())["error"]
    ok = await client.post("/api/proposals/7", json={"decision": "approve", "fingerprint": "f" * 64, "code": "123456"},
                           headers=origin)
    assert (await ok.json())["proposal"]["result"]["output"] == "uid=0"
    assert fake.requests[-1] == {"op": "approve", "id": 7, "fingerprint": "f" * 64, "code": "123456"}
    assert (await client.post("/api/proposals/7", json={"decision": "deny"}, headers=origin)).status == 200
    off = await (await client.post("/api/proposals/switch", json={"scope": "all", "on": False}, headers=origin)).json()
    assert off["enabled"] is False and off["cancelled"] == 1
    assert (await client.post("/api/proposals/7", json={"decision": "approve"})).status == 403  # no Origin


async def test_without_approverd_the_page_says_so(config, tmp_path, aiohttp_client):
    client = await aiohttp_client(make_app(replace(config, approverd_socket=tmp_path / "missing.sock")))
    assert (await client.get("/api/proposals")).status == 401
    assert (await signup(client, "jak", "1234")).status == 201
    data = await (await client.get("/api/proposals")).json()
    assert data["available"] is False and "isn't running" in data["error"]
