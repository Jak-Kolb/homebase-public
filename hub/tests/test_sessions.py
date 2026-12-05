from __future__ import annotations

import re

from homebase.config import COOKIE_NAME
from tests.conftest import login, signup


async def test_session_cookie_is_httponly(client):
    resp = await signup(client, "sess", "1234")
    morsel = resp.cookies[COOKIE_NAME]
    assert morsel.value
    assert morsel["httponly"]
    assert morsel["samesite"].lower() == "strict"
    assert morsel["path"] == "/"


async def test_logout_ends_session(client):
    await signup(client, "sess2", "1234")
    assert (await client.get("/api/me")).status == 200
    out = await client.post(
        "/api/logout",
        headers={"Origin": str(client.make_url("/")).rstrip("/"), "Content-Type": "application/json"},
        json={},
    )
    assert out.status == 200
    assert (await client.get("/api/me")).status == 401


async def test_unknown_session_token_is_ignored(client):
    client.session.cookie_jar.update_cookies({COOKIE_NAME: "not-a-real-token"})
    assert (await client.get("/api/me")).status == 401


async def test_home_redirects_to_login_when_anonymous(client):
    resp = await client.get("/", allow_redirects=False)
    assert resp.status == 302
    assert resp.headers["Location"].startswith("/login")


async def test_login_page_loads(client):
    resp = await client.get("/login")
    assert resp.status == 200
    text = await resp.text()
    assert "homebase" in text
    assert "Password" in text and "PIN" not in text


async def test_login_page_has_no_inline_script(client):
    resp = await client.get("/login")
    assert resp.status == 200
    html = await resp.text()
    assert re.search(r'<script src="/static/app\.js\?v=[0-9a-f]{12}"></script>', html)
    assert "Homebase.loginPage()" not in html
    assert "Create account" not in html  # sign-up only from an invite link
    assert "content-security-policy" in {k.lower() for k in resp.headers}
    csp = resp.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp
    assert "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
