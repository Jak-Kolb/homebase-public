from __future__ import annotations

from homebase.config import Config
from homebase.server import make_app
from tests.conftest import signup


async def test_unknown_host_is_forbidden(data_dir, tools_dir, aiohttp_client):
    cfg = Config(
        bind_host="127.0.0.1",
        bind_port=8080,
        allowed_hosts=frozenset({"100.64.0.10", "homebox.example.ts.net", "homebox"}),
        data_dir=data_dir,
        tools_dir=tools_dir,
        repo_root=data_dir,
    )
    client = await aiohttp_client(make_app(cfg))
    resp = await client.get("/login", headers={"Host": "evil.example:8080"})
    assert resp.status == 403


async def test_allowed_hosts_including_magicdns(client):
    for host in ("100.64.0.10", "homebox.example.ts.net", "homebox"):
        resp = await client.get("/login", headers={"Host": f"{host}:8080"})
        assert resp.status == 200, host


async def test_write_without_origin_is_forbidden(client):
    resp = await client.post(
        "/api/signup",
        json={"username": "noir", "password": "1111-test-password"},
        headers={"Content-Type": "application/json"},
    )
    assert resp.status == 403


async def test_write_with_wrong_origin_is_forbidden(client):
    resp = await signup(client, "noir", "1111", origin="http://evil.example")
    assert resp.status == 403


async def test_get_does_not_need_origin(client):
    assert (await client.get("/login")).status == 200
    assert (await client.get("/health")).status == 200
