import ipaddress
from dataclasses import replace

from homebase import ratelimit
from homebase.server import make_app
from tests.conftest import login, signup


def test_forwarded_address_only_from_a_trusted_proxy():
    class Req:
        remote = "127.0.0.1"
        secure = False
        headers = {"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"}

    ratelimit.configure(())
    assert ratelimit.client_ip(Req) == "127.0.0.1" and not ratelimit.is_https(Req)
    ratelimit.configure((ipaddress.ip_network("127.0.0.1/32"),))
    assert ratelimit.client_ip(Req) == "203.0.113.9" and ratelimit.is_https(Req)
    ratelimit.configure(())


async def test_cookie_is_secure_behind_a_trusted_https_proxy(config, aiohttp_client):
    cfg = replace(config, trusted_proxies=(ipaddress.ip_network("127.0.0.1/32"),))
    client = await aiohttp_client(make_app(cfg))
    assert (await signup(client, "owner", "1111")).status == 201
    resp = await client.post("/api/login", json={"username": "owner", "password": "1111-test-password"},
                             headers={"Origin": str(client.make_url("/")).rstrip("/"), "X-Forwarded-Proto": "https"})
    assert resp.status == 200 and resp.cookies["homebase_session"]["secure"]
    plain = await login(client, "owner", "1111")
    assert not plain.cookies["homebase_session"]["secure"]
